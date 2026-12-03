"""The Flask backend serving the dashboard and its JSON API."""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from flask import Flask, Response, jsonify, request

from error_analysis.context import AnalysisContext
from error_analysis.logging_config import configure_logging
from error_analysis.persistence.records import ClassTriage, Severity
from error_analysis.persistence.repository import ClassGroupConflictError
from error_analysis.serialization import JsonSerializer

log = logging.getLogger(__name__)


class _TriageParser:
    """
    Parses the triage state from a request payload.

    The payload carries the complete state of the original fields (severity, issue number,
    pull request number, fixed flag); absent or ``null`` entries denote their unset values.
    An omitted assignee preserves the current assignment for compatibility with older clients;
    explicit ``null`` or blank text clears it. An omitted archive flag also preserves its current value.
    """

    def parse(self, payload: dict[str, Any], current: ClassTriage) -> ClassTriage:
        """
        :param payload: the decoded request body
        :param current: the triage state recorded so far
        :return: the triage state it describes
        :raises ValueError: if an entry is of the wrong type or carries an unknown value
        """
        return ClassTriage(
            severity=self._parse_severity(payload.get("severity")),
            issue_number=self._parse_number(payload.get("issue_number"), "issue_number"),
            pr_number=self._parse_number(payload.get("pr_number"), "pr_number"),
            fixed=bool(payload.get("fixed", False)),
            assignee=payload.get("assignee", current.assignee),
            archived=self._parse_archived(payload.get("archived", current.archived)),
        )

    @staticmethod
    def _parse_archived(value: Any) -> bool:
        """
        :param value: the payload's archive flag
        :return: whether the class is archived
        :raises ValueError: if the value is not a boolean
        """
        # reject ambiguous values such as strings or numbers
        if not isinstance(value, bool):
            raise ValueError("'archived' must be a boolean")
        return value

    @staticmethod
    def _parse_severity(value: Any) -> Severity | None:
        """
        :param value: the payload's severity entry
        :return: the severity, or ``None`` if none is assigned
        :raises ValueError: if the value is not one of the known severities
        """
        if value is None or value == "":
            return None
        try:
            return Severity(value)
        except ValueError as e:
            known = ", ".join(s.value for s in Severity)
            raise ValueError(f"'severity' must be one of [{known}] or null") from e

    @staticmethod
    def _parse_number(value: Any, field: str) -> int | None:
        """
        :param value: the payload's entry
        :param field: the name of the entry, for error reporting
        :return: the positive number, or ``None`` if none is recorded
        :raises ValueError: if the value is neither a positive integer nor null
        """
        if value is None or value == "":
            return None
        try:
            number = int(value)
        except (TypeError, ValueError) as e:
            raise ValueError(f"'{field}' must be a positive integer or null") from e
        if number <= 0:
            raise ValueError(f"'{field}' must be a positive integer or null")
        return number


class WebBackend:
    """
    The web application of the analysis platform.

    Serves the static dashboard at the root path and provides the JSON endpoints the dashboard
    consumes: class overviews, class details (with insights and members), report details, as well as
    the recording of triage state and manually written insights.
    """

    _DEFAULT_WINDOW_DAYS = 30
    """the time window applied when the client does not request a specific one"""

    _ISSUE_MEMBER_COUNT = 5
    """the number of member reports referenced in a GitHub issue draft"""

    def __init__(self, context: AnalysisContext) -> None:
        """
        :param context: the platform services the endpoints operate on
        """
        self._context = context
        self._triage_parser = _TriageParser()
        self._app = Flask(__name__)
        self._register_routes()

    @property
    def flask_app(self) -> Flask:
        """
        The configured Flask application.
        """
        return self._app

    def _register_routes(self) -> None:
        """
        Registers all routes with the Flask application.
        """
        self._app.add_url_rule("/", view_func=self._index)
        self._app.add_url_rule("/api/classes", view_func=self._list_classes)
        self._app.add_url_rule("/api/versions", view_func=self._list_versions)
        self._app.add_url_rule("/api/classes/<int:class_id>", view_func=self._get_class)
        self._app.add_url_rule("/api/classes/<int:class_id>/triage", view_func=self._set_triage, methods=["PUT"])
        self._app.add_url_rule("/api/classes/<int:class_id>/insights", view_func=self._add_insight, methods=["POST"])
        self._app.add_url_rule("/api/classes/<int:class_id>/insights/<int:insight_id>/issue-draft", view_func=self._get_issue_draft)
        self._app.add_url_rule("/api/classes/<int:class_id>/links", view_func=self._link_classes, methods=["POST"])
        self._app.add_url_rule("/api/classes/<int:class_id>/links", view_func=self._unlink_class, methods=["DELETE"])
        self._app.add_url_rule("/api/class-groups/<int:group_id>/description", view_func=self._set_group_description, methods=["PUT"])
        self._app.add_url_rule("/api/reports/<report_id>", view_func=self._get_report)

    def _index(self) -> Response:
        return self._app.send_static_file("index.html")

    def _list_classes(self) -> Any:
        """
        Delivers class overviews ordered by report count descending.

        Query parameters select the time window (``days``) and optional deployment ``version``.
        Archived classes are hidden unless ``include_archived=true`` is supplied.
        """
        # determine the requested window, version, and archive visibility
        try:
            since = self._requested_window()
            include_archived = request.args.get("include_archived", "false")
            if include_archived not in ("true", "false"):
                raise ValueError("'include_archived' must be true or false")
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        version = request.args.get("version") or None

        # deliver the overviews
        overviews = self._context.repository.list_class_overviews(
            count_since=since, version=version, include_archived=include_archived == "true"
        )
        return jsonify([JsonSerializer.class_overview(o) for o in overviews])

    def _list_versions(self) -> Any:
        """
        Delivers the deployment versions the reports of the requested time window (query parameter
        ``days``) originate from, newest first.
        """
        try:
            since = self._requested_window()
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify(self._context.repository.list_report_versions(since=since))

    def _get_class(self, class_id: int) -> Any:
        """
        Delivers the details of an equivalence class: the class itself, its insights, and its
        most recent members.
        """
        record = self._context.repository.get_class(class_id)
        if record is None:
            return jsonify({"error": f"no equivalence class with id {class_id}"}), 404

        members = self._context.repository.member_report_ids(class_id, limit=50)
        insights = self._context.repository.list_insights(class_id)
        return jsonify(
            {
                **JsonSerializer.equivalence_class(record),
                "group": JsonSerializer.class_group(self._context.repository.get_class_group(class_id)),
                "members": [{"report_id": str(report_id), "created_at": created_at.isoformat()} for report_id, created_at in members],
                "insights": [JsonSerializer.insight(i) for i in insights],
            }
        )

    def _link_classes(self, class_id: int) -> Any:
        """
        Links error classes from a JSON body containing other_class_id and optional description.
        """
        # validate the link target and delegate the atomic membership change
        try:
            payload = self._relationship_payload()
            other_class_id = payload.get("other_class_id")
            if type(other_class_id) is not int or other_class_id <= 0:
                raise ValueError("Error class # must be a positive integer.")
            group = self._context.repository.link_classes(class_id, other_class_id, payload.get("description"))
        except (KeyError, ValueError, ClassGroupConflictError) as error:
            return self._relationship_error(error)
        return jsonify(JsonSerializer.class_group(group))

    def _unlink_class(self, class_id: int) -> Any:
        """
        Unlinks an error class, accepting explicit confirmation to discard a last member's description.
        """
        # validate confirmation before removing membership
        try:
            payload = self._relationship_payload()
            confirmed = payload.get("confirm_description_removal", False)
            if not isinstance(confirmed, bool):
                raise ValueError("'confirm_description_removal' must be a boolean.")
            self._context.repository.unlink_class(class_id, confirm_description_removal=confirmed)
        except (KeyError, ValueError, ClassGroupConflictError) as error:
            return self._relationship_error(error)
        return jsonify({"class_id": class_id, "group": None})

    def _set_group_description(self, group_id: int) -> Any:
        """
        Updates a shared relationship description from the required description JSON field.
        """
        # distinguish an explicit clear from a missing description field
        try:
            payload = self._relationship_payload()
            if "description" not in payload:
                raise ValueError("'description' is required; use empty text or null to clear it.")
            group = self._context.repository.set_group_description(group_id, payload["description"])
        except (KeyError, ValueError, ClassGroupConflictError) as error:
            return self._relationship_error(error)
        return jsonify(JsonSerializer.class_group(group))

    @staticmethod
    def _relationship_payload() -> dict[str, Any]:
        """
        :return: the JSON object supplied for a relationship change
        :raises ValueError: if the request body is not a JSON object
        """
        # reject malformed input before interpreting any relationship fields
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("A JSON object is required.")
        return payload

    @staticmethod
    def _relationship_error(error: Exception) -> tuple[Response, int]:
        """
        :param error: the rejected relationship operation
        :return: an actionable error with its HTTP status
        """
        # distinguish unknown members, conflicting descriptions, and invalid input
        status = 404 if isinstance(error, KeyError) else 409 if isinstance(error, ClassGroupConflictError) else 400
        return jsonify({"error": str(error.args[0])}), status

    def _set_triage(self, class_id: int) -> Any:
        """
        Records the triage state of an equivalence class from the request body.
        """
        # resolve the class whose triage state is being edited
        current = self._context.repository.get_class(class_id)
        if current is None:
            return jsonify({"error": f"no equivalence class with id {class_id}"}), 404

        # parse the submitted state
        try:
            triage = self._triage_parser.parse(request.get_json(silent=True) or {}, current.triage)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # record it
        try:
            record = self._context.repository.set_triage(class_id, triage)
        except KeyError:
            return jsonify({"error": f"no equivalence class with id {class_id}"}), 404
        return jsonify(JsonSerializer.equivalence_class(record))

    def _add_insight(self, class_id: int) -> Any:
        """
        Stores a manually written insight for an equivalence class, as given by the request body's
        ``markdown`` and optional ``author`` entries. The analyzed report is the one given by
        ``analyzed_report_id``, defaulting to the class's most recent member.
        """
        # validate the referenced class and the submitted content
        if self._context.repository.get_class(class_id) is None:
            return jsonify({"error": f"no equivalence class with id {class_id}"}), 404
        payload = request.get_json(silent=True) or {}
        markdown = str(payload.get("markdown") or "").strip()
        if not markdown:
            return jsonify({"error": "'markdown' must not be empty"}), 400

        # resolve the analyzed report
        try:
            analyzed_report_id = self._resolve_analyzed_report(class_id, payload.get("analyzed_report_id"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # store the insight
        insight = self._context.repository.add_insight(
            class_id=class_id,
            analyzed_report_id=analyzed_report_id,
            markdown=markdown,
            author=str(payload.get("author") or "").strip() or None,
        )
        return jsonify(JsonSerializer.insight(insight)), 201

    def _get_issue_draft(self, class_id: int, insight_id: int) -> Any:
        """
        Delivers the GitHub issue draft for an insight: title, body, and the URL of GitHub's issue
        creation form with the content prefilled.
        """
        # resolve the class and the insight
        record = self._context.repository.get_class(class_id)
        if record is None:
            return jsonify({"error": f"no equivalence class with id {class_id}"}), 404
        insight = next((i for i in self._context.repository.list_insights(class_id) if i.id == insight_id), None)
        if insight is None:
            return jsonify({"error": f"no insight with id {insight_id} for class {class_id}"}), 404

        # compose the draft from the class, the insight, and its member reports
        overview = next((o for o in self._context.repository.list_class_overviews() if o.equivalence_class.id == class_id), None)
        members = self._context.repository.member_report_ids(class_id, limit=self._ISSUE_MEMBER_COUNT)
        draft = self._context.issue_draft_factory.create_draft(
            equivalence_class=record,
            insight=insight,
            report_count=overview.report_count if overview is not None else 0,
            member_report_ids=[report_id for report_id, _ in members],
        )
        return jsonify({"title": draft.title, "body": draft.body, "form_url": draft.form_url})

    def _get_report(self, report_id: str) -> Any:
        """
        Delivers the full details of an error report, retrieved live from the report source.
        """
        try:
            parsed_id = UUID(report_id)
        except ValueError:
            return jsonify({"error": f"invalid report id '{report_id}'"}), 400
        return jsonify(JsonSerializer.report(self._context.provider.get_report(parsed_id)))

    def _requested_window(self) -> datetime:
        """
        :return: the start of the time window requested via the ``days`` query parameter
        :raises ValueError: if the parameter is not an integer
        """
        try:
            days = int(request.args.get("days", self._DEFAULT_WINDOW_DAYS))
        except ValueError as e:
            raise ValueError("query parameter 'days' must be an integer") from e
        return datetime.now(UTC) - timedelta(days=days)

    def _resolve_analyzed_report(self, class_id: int, raw_report_id: Any) -> UUID:
        """
        :param class_id: the identifier of the equivalence class the insight pertains to
        :param raw_report_id: the report identifier given in the request, if any
        :return: the given report identifier, or that of the class's most recent member if none was given
        :raises ValueError: if the given identifier is malformed, or if no identifier was given and the
            class has no members
        """
        if raw_report_id:
            try:
                return UUID(str(raw_report_id))
            except ValueError as e:
                raise ValueError(f"invalid report id '{raw_report_id}'") from e

        members = self._context.repository.member_report_ids(class_id, limit=1)
        if not members:
            raise ValueError("'analyzed_report_id' is required, as the class has no member reports")
        return members[0][0]


def main() -> None:
    """
    Runs the web backend as a development server on the interface and port given on the command line.
    """
    # parse the command line
    parser = argparse.ArgumentParser(description="Runs the Penpot error report analysis dashboard.")
    parser.add_argument("--host", default="127.0.0.1", help="the interface to bind to")
    parser.add_argument("--port", type=int, default=5100, help="the port to listen on")
    args = parser.parse_args()

    # run the server
    configure_logging()
    backend = WebBackend(AnalysisContext.create_default(initialize_schema=False))
    backend.flask_app.run(host=args.host, port=args.port)
