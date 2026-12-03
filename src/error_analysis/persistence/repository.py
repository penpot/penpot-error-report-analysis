"""The abstract interface of the analysis database."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping
from datetime import datetime
from uuid import UUID

from error_analysis.fingerprint.algorithm import Fingerprint
from error_analysis.persistence.records import (
    ClassOverview,
    ClassResolution,
    ClassTriage,
    EquivalenceClassGroup,
    EquivalenceClassRecord,
    InsightRecord,
    ReportMove,
)


class ClassGroupConflictError(Exception):
    """
    A relationship change that requires the caller to reconcile descriptions or confirm their removal.
    """


class AnalysisRepository(ABC):
    """
    The store for equivalence class associations and gathered insights.

    The repository deliberately does not store error reports themselves (these live in the Penpot
    database); it stores only class membership, per-class metadata caches, and analysis insights.
    """

    @abstractmethod
    def get_or_create_class(self, fingerprint: Fingerprint, exemplar_hint: str) -> ClassResolution:
        """
        Retrieves the equivalence class with the given fingerprint digest, creating it if it does not exist.

        :param fingerprint: the fingerprint identifying the class
        :param exemplar_hint: the raw hint of a member report, cached at class creation for display purposes
        :return: the resolution, carrying the class and whether it was newly created
        """

    @abstractmethod
    def create_manual_class(self, hint: str, signature: str) -> EquivalenceClassRecord:
        """
        Creates an equivalence class that is not derived from a fingerprint and is therefore populated
        by moving reports into it.

        :param hint: the hint characterizing the class, taking the place of a member report's cached hint
        :param signature: the description of what unites the class, taking the place of a fingerprint signature
        :return: the created class
        """

    @abstractmethod
    def move_reports(self, report_ids: Collection[UUID], target_class_id: int) -> ReportMove:
        """
        Moves the given reports to the given equivalence class, adjusting the first/last-seen instants
        of the target class and of the classes the reports are taken from. Reports that already belong
        to the target class are left alone. The move is atomic: either all given reports are moved or
        none is.

        :param report_ids: the identifiers of the reports to move
        :param target_class_id: the identifier of the equivalence class the reports are to belong to
        :return: the outcome of the move
        :raises KeyError: if no class with the given identifier exists, or if any of the given reports
            is not associated with a class
        """

    @abstractmethod
    def associate(self, report_id: UUID, class_id: int, report_created_at: datetime, report_version: str | None = None) -> None:
        """
        Associates the given report with the given equivalence class, updating the class's
        first/last-seen instants accordingly. The operation is idempotent.

        :param report_id: the identifier of the report
        :param class_id: the identifier of the equivalence class
        :param report_created_at: the creation instant of the report
        :param report_version: the deployment version the report originates from, if known
        """

    @abstractmethod
    def associated_report_ids(self, report_ids: Collection[UUID]) -> set[UUID]:
        """
        Determines which of the given reports are already associated with an equivalence class.

        :param report_ids: the report identifiers to check
        :return: the subset of identifiers for which an association exists
        """

    @abstractmethod
    def member_report_ids(self, class_id: int, limit: int | None = None, newest_first: bool = True) -> list[tuple[UUID, datetime]]:
        """
        Retrieves the reports associated with the given equivalence class.

        :param class_id: the identifier of the equivalence class
        :param limit: the maximum number of reports to return; unbounded if ``None``
        :param newest_first: whether to order by report creation instant descending (rather than ascending)
        :return: pairs of report identifier and report creation instant
        """

    @abstractmethod
    def get_class(self, class_id: int) -> EquivalenceClassRecord | None:
        """
        :param class_id: the identifier of the equivalence class
        :return: the equivalence class, or ``None`` if no class with the given identifier exists
        """

    @abstractmethod
    def get_class_group(self, class_id: int) -> EquivalenceClassGroup | None:
        """
        :param class_id: the error class whose relationship is requested
        :return: its group with all members, or None if unlinked
        :raises KeyError: if the error class does not exist
        """

    @abstractmethod
    def link_classes(self, class_id: int, other_class_id: int, description: str | None = None) -> EquivalenceClassGroup:
        """
        Links two error classes, combining their existing groups when necessary.

        :param class_id: the first error class
        :param other_class_id: the second error class
        :param description: text used only if neither existing group has a description
        :return: the resulting group
        :raises KeyError: if either error class does not exist
        :raises ValueError: if the identifiers are equal or the description is invalid
        :raises ClassGroupConflictError: if existing group descriptions differ
        """

    @abstractmethod
    def unlink_class(self, class_id: int, *, confirm_description_removal: bool = False) -> None:
        """
        Removes an error class from its group, retaining single-member groups and deleting empty groups.

        :param class_id: the error class to unlink; already unlinked classes are unchanged
        :param confirm_description_removal: confirmation to delete a described group's last membership
        :raises KeyError: if the error class does not exist
        :raises ClassGroupConflictError: if deleting the last membership would discard an unconfirmed description
        """

    @abstractmethod
    def set_group_description(self, group_id: int, description: str | None) -> EquivalenceClassGroup:
        """
        :param group_id: the group whose shared relationship description is being edited
        :param description: the replacement text, or blank/null to clear it
        :return: the updated group with its members
        :raises KeyError: if the group does not exist
        :raises ValueError: if the description is invalid
        """

    @abstractmethod
    def list_class_overviews(
        self, count_since: datetime | None = None, version: str | None = None, *, include_archived: bool = True
    ) -> list[ClassOverview]:
        """
        Retrieves all equivalence classes together with aggregate statistics, ordered by report count descending.

        :param count_since: if given, only reports created after this instant contribute to the report counts,
            and classes without any such report are omitted
        :param version: if given, only reports originating from this deployment version contribute to the
            report counts, and classes without any such report are omitted
        :param include_archived: whether archived classes are included; enabled by default for analysis workflows
        :return: the class overviews
        """

    @abstractmethod
    def record_report_versions(self, versions: Mapping[UUID, str]) -> int:
        """
        Records the deployment version of reports that were associated before their version was
        recorded, leaving associations that already carry a version untouched.

        :param versions: the version of each report, keyed by report identifier
        :return: the number of associations that were updated
        """

    @abstractmethod
    def list_report_versions(self, since: datetime | None = None) -> list[str]:
        """
        Retrieves the deployment versions the associated reports originate from, newest first.

        Reports classified before version recording was introduced carry no version and are not represented.

        :param since: if given, only reports created after this instant are considered
        :return: the distinct versions
        """

    @abstractmethod
    def add_insight(self, class_id: int, analyzed_report_id: UUID, markdown: str, author: str | None = None) -> InsightRecord:
        """
        Stores an insight for the given equivalence class.

        :param class_id: the identifier of the equivalence class the insight pertains to
        :param analyzed_report_id: the identifier of the concrete report instance that was analyzed
        :param markdown: the insight content in markdown format
        :param author: the author of the insight (e.g. an LLM model name)
        :return: the stored insight
        """

    @abstractmethod
    def set_triage(self, class_id: int, triage: ClassTriage) -> EquivalenceClassRecord:
        """
        Records the triage state of the given equivalence class, replacing the state recorded so far.

        :param class_id: the identifier of the equivalence class
        :param triage: the triage state to record
        :return: the updated equivalence class
        :raises KeyError: if no class with the given identifier exists
        """

    @abstractmethod
    def list_insights(self, class_id: int) -> list[InsightRecord]:
        """
        Retrieves the insights stored for the given equivalence class, oldest first.

        :param class_id: the identifier of the equivalence class
        :return: the insights
        """
