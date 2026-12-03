"""SQLAlchemy-backed implementation of the analysis repository."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, event, false, func, inspect, select, update
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.schema import CreateColumn
from sqlalchemy.types import TypeDecorator

from error_analysis.fingerprint.algorithm import Fingerprint
from error_analysis.persistence.records import (
    ClassOverview,
    ClassResolution,
    ClassTriage,
    EquivalenceClassGroup,
    EquivalenceClassRecord,
    InsightRecord,
    ReportMove,
    Severity,
)
from error_analysis.persistence.repository import AnalysisRepository, ClassGroupConflictError

log = logging.getLogger(__name__)


class _UtcDateTime(TypeDecorator[datetime]):
    """
    A datetime column type that persists timezone-aware instants as naive UTC values and restores
    awareness on retrieval, yielding backend-independent behavior.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


class _Base(DeclarativeBase):
    """
    The declarative base of the analysis schema.
    """


class _EquivalenceClassEntity(_Base):
    __tablename__ = "equivalence_class"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    signature: Mapped[str] = mapped_column(Text)
    algorithm_version: Mapped[int] = mapped_column(Integer)
    exemplar_hint: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(_UtcDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(_UtcDateTime)
    issue_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    severity: Mapped[str | None] = mapped_column(String(20), nullable=True)
    fixed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    assignee: Mapped[str | None] = mapped_column(Text, nullable=True)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())

    def to_record(self) -> EquivalenceClassRecord:
        return EquivalenceClassRecord(
            id=self.id,
            digest=self.digest,
            signature=self.signature,
            algorithm_version=self.algorithm_version,
            exemplar_hint=self.exemplar_hint,
            first_seen_at=self.first_seen_at,
            last_seen_at=self.last_seen_at,
            triage=ClassTriage(
                severity=Severity(self.severity) if self.severity else None,
                issue_number=self.issue_number,
                pr_number=self.pr_number,
                fixed=bool(self.fixed),
                assignee=self.assignee,
                archived=self.archived,
            ),
        )

    def apply_triage(self, triage: ClassTriage) -> None:
        """
        Writes the given triage state to the entity's columns.

        :param triage: the triage state to apply
        """
        self.severity = triage.severity.value if triage.severity is not None else None
        self.issue_number = triage.issue_number
        self.pr_number = triage.pr_number
        self.fixed = triage.fixed
        self.assignee = triage.assignee
        self.archived = triage.archived


class _EquivalenceClassGroupEntity(_Base):
    __tablename__ = "equivalence_class_group"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class _ClassGroupMembershipEntity(_Base):
    __tablename__ = "class_group_membership"

    class_id: Mapped[int] = mapped_column(ForeignKey("equivalence_class.id"), primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("equivalence_class_group.id"), index=True)


class _ReportAssociationEntity(_Base):
    __tablename__ = "report_association"

    report_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    class_id: Mapped[int] = mapped_column(ForeignKey("equivalence_class.id"), index=True)
    report_created_at: Mapped[datetime] = mapped_column(_UtcDateTime, index=True)
    report_version: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)


class _InsightEntity(_Base):
    __tablename__ = "insight"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    class_id: Mapped[int] = mapped_column(ForeignKey("equivalence_class.id"), index=True)
    analyzed_report_id: Mapped[str] = mapped_column(String(36))
    markdown: Mapped[str] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(_UtcDateTime)

    def to_record(self) -> InsightRecord:
        return InsightRecord(
            id=self.id,
            class_id=self.class_id,
            analyzed_report_id=UUID(self.analyzed_report_id),
            markdown=self.markdown,
            author=self.author,
            created_at=self.created_at,
        )


class SqlAnalysisRepository(AnalysisRepository):
    """
    An analysis repository backed by a relational database via SQLAlchemy.

    Schema creation and upgrades can be disabled for processes that use an existing database.
    """

    _ID_QUERY_CHUNK_SIZE = 10_000
    """the maximum number of identifiers per bulk lookup query, staying well below SQLite's
    limit of 32766 bind variables per statement"""

    def __init__(self, engine_url: str, *, initialize_schema: bool = True) -> None:
        """
        :param engine_url: the SQLAlchemy engine URL of the backing database
        :param initialize_schema: whether to create missing tables and apply schema upgrades
        """
        # prepare database access
        self._engine = create_engine(engine_url)
        self._tune_sqlite(self._engine)
        self._session_factory = sessionmaker(self._engine, expire_on_commit=False)

        # initialize the schema only in processes responsible for schema changes
        if initialize_schema:
            _Base.metadata.create_all(self._engine)
            self._upgrade_schema()

    def _upgrade_schema(self) -> None:
        """
        Adds columns and indexes that the schema defines but an existing database lacks.

        Tables that already exist are left untouched by the schema creation, so databases created by
        an earlier version of the schema are brought up to date here. Column definitions retain
        database defaults and nullability and must satisfy the database's ADD COLUMN restrictions.
        Existing column definitions are not changed.
        """
        # add the columns absent from the existing tables
        inspector = inspect(self._engine)
        for table in _Base.metadata.sorted_tables:
            existing_columns = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing_columns:
                    column_definition = CreateColumn(column).compile(dialect=self._engine.dialect)
                    table_name = self._engine.dialect.identifier_preparer.format_table(table)
                    log.info("Adding missing column %s.%s to the database schema", table.name, column.name)
                    with self._engine.begin() as connection:
                        connection.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {column_definition}")

        # create the indexes covering columns that were added after their table's creation
        with self._engine.begin() as connection:
            for table in _Base.metadata.sorted_tables:
                for index in table.indexes:
                    index.create(connection, checkfirst=True)

    @staticmethod
    def _tune_sqlite(engine: Any) -> None:
        """
        Applies performance pragmas to SQLite connections (write-ahead logging with relaxed
        synchronization), avoiding a full fsync per transaction. Has no effect for other backends.

        :param engine: the engine to tune
        """
        if engine.dialect.name != "sqlite":
            return

        @event.listens_for(engine, "connect")
        def _apply_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

    @classmethod
    def for_sqlite(cls, db_file: Path, *, initialize_schema: bool = True) -> SqlAnalysisRepository:
        """
        Creates a repository backed by a SQLite database file, creating parent directories as needed.

        :param db_file: the path of the SQLite database file
        :param initialize_schema: whether to create missing tables and apply schema upgrades
        :return: the repository
        """
        # open the repository with the requested schema initialization policy
        db_file.parent.mkdir(parents=True, exist_ok=True)
        return cls(f"sqlite:///{db_file}", initialize_schema=initialize_schema)

    def get_or_create_class(self, fingerprint: Fingerprint, exemplar_hint: str) -> ClassResolution:
        with self._session_factory.begin() as session:
            # return the existing class if one matches the digest
            existing = session.scalars(select(_EquivalenceClassEntity).where(_EquivalenceClassEntity.digest == fingerprint.digest)).first()
            if existing is not None:
                return ClassResolution(equivalence_class=existing.to_record(), created=False)

            # create a new class, initializing the seen-instant cache to the current time as a placeholder
            # (the instants are refined by subsequent associations)
            now = datetime.now(UTC)
            entity = _EquivalenceClassEntity(
                digest=fingerprint.digest,
                signature=fingerprint.signature,
                algorithm_version=fingerprint.algorithm_version,
                exemplar_hint=exemplar_hint,
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add(entity)
            session.flush()
            return ClassResolution(equivalence_class=entity.to_record(), created=True)

    def create_manual_class(self, hint: str, signature: str) -> EquivalenceClassRecord:
        with self._session_factory.begin() as session:
            # create the class with a synthetic digest, which no fingerprint can match, and with the
            # seen-instant cache initialized to the current time (the instants follow the members moved in)
            now = datetime.now(UTC)
            entity = _EquivalenceClassEntity(
                digest=EquivalenceClassRecord.new_manual_digest(),
                signature=signature,
                algorithm_version=EquivalenceClassRecord.MANUAL_ALGORITHM_VERSION,
                exemplar_hint=hint,
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add(entity)
            session.flush()
            return entity.to_record()

    def move_reports(self, report_ids: Collection[UUID], target_class_id: int) -> ReportMove:
        with self._session_factory.begin() as session:
            # resolve the target class and the associations of the given reports, rejecting unknown identifiers
            target = session.get(_EquivalenceClassEntity, target_class_id)
            if target is None:
                raise KeyError(f"No equivalence class with id {target_class_id}")
            associations = self._associations(session, report_ids)
            if unknown := sorted(str(report_id) for report_id in report_ids if report_id not in associations):
                raise KeyError(f"No equivalence class association exists for the reports {unknown}")

            # reassign the associations that do not point to the target class yet
            moved: list[UUID] = []
            retained: list[UUID] = []
            source_class_ids: set[int] = set()
            for report_id in dict.fromkeys(report_ids):
                association = associations[report_id]
                if association.class_id == target_class_id:
                    retained.append(report_id)
                    continue
                source_class_ids.add(association.class_id)
                association.class_id = target_class_id
                moved.append(report_id)
            session.flush()

            # recompute the seen-instant caches, which the reassignment widens for the target class
            # and may narrow for the source classes
            self._refresh_seen_instants(session, target_class_id)
            emptied = [class_id for class_id in sorted(source_class_ids) if not self._refresh_seen_instants(session, class_id)]

            return ReportMove(
                target_class=target.to_record(),
                moved_report_ids=tuple(moved),
                retained_report_ids=tuple(retained),
                source_class_ids=tuple(sorted(source_class_ids)),
                emptied_class_ids=tuple(emptied),
            )

    def associate(self, report_id: UUID, class_id: int, report_created_at: datetime, report_version: str | None = None) -> None:
        with self._session_factory.begin() as session:
            # insert the association unless it already exists
            if session.get(_ReportAssociationEntity, str(report_id)) is None:
                session.add(
                    _ReportAssociationEntity(
                        report_id=str(report_id),
                        class_id=class_id,
                        report_created_at=report_created_at,
                        report_version=report_version,
                    )
                )

            # widen the class's seen-instant cache to cover the report
            entity = session.get(_EquivalenceClassEntity, class_id)
            if entity is not None:
                entity.first_seen_at = min(entity.first_seen_at, self._as_utc(report_created_at))
                entity.last_seen_at = max(entity.last_seen_at, self._as_utc(report_created_at))

    def associated_report_ids(self, report_ids: Collection[UUID]) -> set[UUID]:
        with self._session_factory() as session:
            # query in chunks, as each id is a bind variable and SQLite caps these per statement
            id_strings = [str(report_id) for report_id in report_ids]
            found: set[UUID] = set()
            for start in range(0, len(id_strings), self._ID_QUERY_CHUNK_SIZE):
                chunk = id_strings[start : start + self._ID_QUERY_CHUNK_SIZE]
                rows = session.scalars(
                    select(_ReportAssociationEntity.report_id).where(_ReportAssociationEntity.report_id.in_(chunk))
                ).all()
                found.update(UUID(row) for row in rows)
            return found

    def member_report_ids(self, class_id: int, limit: int | None = None, newest_first: bool = True) -> list[tuple[UUID, datetime]]:
        with self._session_factory() as session:
            order = _ReportAssociationEntity.report_created_at.desc() if newest_first else _ReportAssociationEntity.report_created_at.asc()
            statement = select(_ReportAssociationEntity).where(_ReportAssociationEntity.class_id == class_id).order_by(order)
            if limit is not None:
                statement = statement.limit(limit)
            return [(UUID(entity.report_id), entity.report_created_at) for entity in session.scalars(statement).all()]

    def get_class(self, class_id: int) -> EquivalenceClassRecord | None:
        with self._session_factory() as session:
            entity = session.get(_EquivalenceClassEntity, class_id)
            return entity.to_record() if entity is not None else None

    def get_class_group(self, class_id: int) -> EquivalenceClassGroup | None:
        with self._session_factory() as session:
            # read membership and descriptions from one SQLite snapshot during concurrent edits
            if self._engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")

            # resolve the membership independently of dashboard filters
            self._require_class(session, class_id)
            membership = session.get(_ClassGroupMembershipEntity, class_id)
            if membership is None:
                return None
            return self._group_record(session, self._require_group(session, membership.group_id))

    def link_classes(self, class_id: int, other_class_id: int, description: str | None = None) -> EquivalenceClassGroup:
        # validate the supplied relationship without changing persistent state
        if class_id == other_class_id:
            raise ValueError("An error class cannot be linked to itself.")
        description = EquivalenceClassGroup.normalize_description(description)

        with self._group_transaction() as session:
            # resolve both classes before creating or moving any membership
            self._require_class(session, class_id)
            self._require_class(session, other_class_id)
            memberships = [session.get(_ClassGroupMembershipEntity, identifier) for identifier in (class_id, other_class_id)]
            group_ids = sorted({membership.group_id for membership in memberships if membership is not None})
            groups = [self._require_group(session, identifier) for identifier in group_ids]

            # leave an established link unchanged
            if len(groups) == 1 and all(membership is not None for membership in memberships):
                return self._group_record(session, groups[0])

            # retain existing descriptions and reject a lossy merge before making changes
            descriptions = {group.description for group in groups if group.description}
            if len(descriptions) > 1:
                raise ClassGroupConflictError(
                    "These error classes have different relationship descriptions. Reconcile or clear one description before linking them."
                )
            retained_description = next(iter(descriptions), description)
            if groups:
                group = groups[0]
                group.description = retained_description
            else:
                group = _EquivalenceClassGroupEntity(description=retained_description)
                session.add(group)
                session.flush()

            # combine entire groups and attach previously unlinked error classes
            for source in groups[1:]:
                session.execute(
                    update(_ClassGroupMembershipEntity).where(_ClassGroupMembershipEntity.group_id == source.id).values(group_id=group.id)
                )
                session.delete(source)
            for identifier, membership in zip((class_id, other_class_id), memberships, strict=True):
                if membership is None:
                    session.add(_ClassGroupMembershipEntity(class_id=identifier, group_id=group.id))
            session.flush()
            return self._group_record(session, group)

    def unlink_class(self, class_id: int, *, confirm_description_removal: bool = False) -> None:
        with self._group_transaction() as session:
            # resolve the current membership and leave unlinked error classes unchanged
            self._require_class(session, class_id)
            membership = session.get(_ClassGroupMembershipEntity, class_id)
            if membership is None:
                return
            group = self._require_group(session, membership.group_id)
            member_count = session.scalar(
                select(func.count()).select_from(_ClassGroupMembershipEntity).where(_ClassGroupMembershipEntity.group_id == group.id)
            )

            # protect the description even when another caller changed membership after the UI loaded
            if member_count == 1 and group.description and not confirm_description_removal:
                raise ClassGroupConflictError(
                    "This is the last linked error class. Unlinking it also removes the relationship description. "
                    "Confirm description removal to continue."
                )

            # retain single-member groups and remove only groups that become empty
            session.delete(membership)
            session.flush()
            if member_count == 1:
                session.delete(group)

    def set_group_description(self, group_id: int, description: str | None) -> EquivalenceClassGroup:
        # normalize the shared description without imposing a length limit
        description = EquivalenceClassGroup.normalize_description(description)
        with self._group_transaction() as session:
            group = self._require_group(session, group_id)
            group.description = description
            session.flush()
            return self._group_record(session, group)

    @contextmanager
    def _group_transaction(self) -> Iterator[Session]:
        """
        Serializes SQLite relationship changes before reading membership or descriptions.
        """
        # acquire the SQLite writer lock before evaluating relationship invariants
        with self._session_factory.begin() as session:
            if self._engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session

    @staticmethod
    def _require_class(session: Session, class_id: int) -> _EquivalenceClassEntity:
        """
        :param session: the active database session
        :param class_id: the required error class
        :return: the stored error class
        :raises KeyError: if the error class does not exist
        """
        # reject missing endpoints before a relationship is changed
        entity = session.get(_EquivalenceClassEntity, class_id)
        if entity is None:
            raise KeyError(f"Error class #{class_id} does not exist.")
        return entity

    @staticmethod
    def _require_group(session: Session, group_id: int) -> _EquivalenceClassGroupEntity:
        """
        :param session: the active database session
        :param group_id: the required group
        :return: the stored group
        :raises KeyError: if the group no longer exists
        """
        # reject a stale group identifier instead of updating an unrelated relationship
        entity = session.get(_EquivalenceClassGroupEntity, group_id)
        if entity is None:
            raise KeyError("This relationship no longer exists. Reload the error class.")
        return entity

    @staticmethod
    def _group_record(session: Session, group: _EquivalenceClassGroupEntity) -> EquivalenceClassGroup:
        """
        :param session: the active database session
        :param group: the group to describe
        :return: the group and all its members, ordered by error class number
        """
        # include archived and out-of-window error classes in relationship navigation
        members = session.scalars(
            select(_EquivalenceClassEntity)
            .join(_ClassGroupMembershipEntity, _ClassGroupMembershipEntity.class_id == _EquivalenceClassEntity.id)
            .where(_ClassGroupMembershipEntity.group_id == group.id)
            .order_by(_EquivalenceClassEntity.id)
        )
        return EquivalenceClassGroup(group.id, group.description, tuple(member.to_record() for member in members))

    def list_class_overviews(
        self, count_since: datetime | None = None, version: str | None = None, *, include_archived: bool = True
    ) -> list[ClassOverview]:
        with self._session_factory() as session:
            # collect report and insight counts for the requested window and version
            report_counts = self._report_counts(session, count_since, version)
            insight_counts = self._insight_counts(session)

            # restrict dashboard listings without changing analysis workflows
            statement = select(_EquivalenceClassEntity)
            if not include_archived:
                statement = statement.where(_EquivalenceClassEntity.archived.is_(False))

            # assemble overviews for classes matching the report filters
            restricted = count_since is not None or version is not None
            overviews = [
                ClassOverview(
                    equivalence_class=entity.to_record(),
                    report_count=report_counts.get(entity.id, 0),
                    insight_count=insight_counts.get(entity.id, 0),
                )
                for entity in session.scalars(statement).all()
                if not restricted or report_counts.get(entity.id, 0) > 0
            ]
            return sorted(overviews, key=lambda o: o.report_count, reverse=True)

    def record_report_versions(self, versions: Mapping[UUID, str]) -> int:
        with self._session_factory.begin() as session:
            # group the reports by version, so that one statement covers all reports of a version
            reports_by_version: dict[str, list[str]] = defaultdict(list)
            for report_id, version in versions.items():
                reports_by_version[version].append(str(report_id))

            # update the associations that do not carry a version yet, querying ids in chunks
            updated = 0
            for version, report_ids in reports_by_version.items():
                for start in range(0, len(report_ids), self._ID_QUERY_CHUNK_SIZE):
                    chunk = report_ids[start : start + self._ID_QUERY_CHUNK_SIZE]
                    result: Any = session.execute(
                        update(_ReportAssociationEntity)
                        .where(_ReportAssociationEntity.report_id.in_(chunk), _ReportAssociationEntity.report_version.is_(None))
                        .values(report_version=version)
                    )
                    updated += result.rowcount
            return updated

    def list_report_versions(self, since: datetime | None = None) -> list[str]:
        with self._session_factory() as session:
            statement = (
                select(_ReportAssociationEntity.report_version).where(_ReportAssociationEntity.report_version.is_not(None)).distinct()
            )
            if since is not None:
                statement = statement.where(_ReportAssociationEntity.report_created_at > since)
            versions = [version for version in session.scalars(statement).all() if version is not None]
            return sorted(versions, key=self._version_sort_key, reverse=True)

    def add_insight(self, class_id: int, analyzed_report_id: UUID, markdown: str, author: str | None = None) -> InsightRecord:
        with self._session_factory.begin() as session:
            entity = _InsightEntity(
                class_id=class_id,
                analyzed_report_id=str(analyzed_report_id),
                markdown=markdown,
                author=author,
                created_at=datetime.now(UTC),
            )
            session.add(entity)
            session.flush()
            return entity.to_record()

    def set_triage(self, class_id: int, triage: ClassTriage) -> EquivalenceClassRecord:
        with self._session_factory.begin() as session:
            entity = session.get(_EquivalenceClassEntity, class_id)
            if entity is None:
                raise KeyError(f"No equivalence class with id {class_id}")
            entity.apply_triage(triage)
            session.flush()
            return entity.to_record()

    def list_insights(self, class_id: int) -> list[InsightRecord]:
        with self._session_factory() as session:
            statement = select(_InsightEntity).where(_InsightEntity.class_id == class_id).order_by(_InsightEntity.created_at.asc())
            return [entity.to_record() for entity in session.scalars(statement).all()]

    @classmethod
    def _associations(cls, session: Session, report_ids: Collection[UUID]) -> dict[UUID, _ReportAssociationEntity]:
        """
        :param session: the session to query in
        :param report_ids: the identifiers of the reports whose associations are sought
        :return: the existing associations, keyed by report identifier
        """
        id_strings = [str(report_id) for report_id in report_ids]
        associations: dict[UUID, _ReportAssociationEntity] = {}
        for start in range(0, len(id_strings), cls._ID_QUERY_CHUNK_SIZE):
            chunk = id_strings[start : start + cls._ID_QUERY_CHUNK_SIZE]
            statement = select(_ReportAssociationEntity).where(_ReportAssociationEntity.report_id.in_(chunk))
            associations.update({UUID(entity.report_id): entity for entity in session.scalars(statement).all()})
        return associations

    @classmethod
    def _refresh_seen_instants(cls, session: Session, class_id: int) -> bool:
        """
        Recomputes the given class's cached first/last-seen instants from its member reports, retaining
        the cached instants if the class has no members.

        :param session: the session to work in
        :param class_id: the identifier of the equivalence class
        :return: whether the class has any member report
        """
        # determine the extent of the class's member reports
        first_seen, last_seen = session.execute(
            select(func.min(_ReportAssociationEntity.report_created_at), func.max(_ReportAssociationEntity.report_created_at)).where(
                _ReportAssociationEntity.class_id == class_id
            )
        ).one()
        if first_seen is None or last_seen is None:
            return False

        # write the extent to the class's cache
        entity = session.get(_EquivalenceClassEntity, class_id)
        if entity is not None:
            entity.first_seen_at = cls._as_utc(first_seen)
            entity.last_seen_at = cls._as_utc(last_seen)
        return True

    @staticmethod
    def _report_counts(session: Session, count_since: datetime | None, version: str | None = None) -> dict[int, int]:
        """
        :param session: the session to query in
        :param count_since: if given, only reports created after this instant are counted
        :param version: if given, only reports originating from this deployment version are counted
        :return: a mapping from class identifier to the number of associated reports
        """
        statement: Any = select(_ReportAssociationEntity.class_id, func.count()).group_by(_ReportAssociationEntity.class_id)
        if count_since is not None:
            statement = statement.where(_ReportAssociationEntity.report_created_at > count_since)
        if version is not None:
            statement = statement.where(_ReportAssociationEntity.report_version == version)
        return {row[0]: row[1] for row in session.execute(statement)}

    @staticmethod
    def _insight_counts(session: Session) -> dict[int, int]:
        """
        :param session: the session to query in
        :return: a mapping from class identifier to the number of stored insights
        """
        statement = select(_InsightEntity.class_id, func.count()).group_by(_InsightEntity.class_id)
        return {row[0]: row[1] for row in session.execute(statement)}

    @staticmethod
    def _version_sort_key(version: str) -> list[tuple[int, int | str]]:
        """
        :param version: the version designation to derive a sort key from
        :return: a key ordering version designations naturally, i.e. comparing embedded numbers
            numerically rather than lexicographically (2.10.0 thus ranking above 2.9.1)
        """
        return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", version) if part]

    @staticmethod
    def _as_utc(instant: datetime) -> datetime:
        """
        :param instant: the instant to convert; a naive value is interpreted as UTC
        :return: the instant as a timezone-aware UTC value
        """
        if instant.tzinfo is None:
            return instant.replace(tzinfo=UTC)
        return instant.astimezone(UTC)
