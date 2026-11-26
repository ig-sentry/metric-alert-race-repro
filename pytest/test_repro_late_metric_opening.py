"""
Repro: a metric issue regression (opening) whose post-processing runs after the
issue has already resolved gets no opening notification.

Findings:
1. post_process does NOT drop a late regression: process_inbox_adds sets the
   in-memory group back to UNRESOLVED before the is_unresolved() guard.
2. process_workflows still dispatches the action for a late opening (frequency 0).
3. The metric alert payload is built from the group's current status, so a late
   opening goes out as "resolved", not "critical".

Replay repro (OccurrenceReplayLosesRegressionTest and
test_replayed_opening_has_no_regression_flag): when the occurrence consumer
processes the same opening message twice (offset commit rejected during a
rebalance), the second pass sees the group already unresolved and emits
is_regression=False. Post-processing runs at most once per occurrence, so if
the replay's copy is the one that runs, no regression trigger matches.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import cast
from unittest.mock import MagicMock, patch

from django.utils import timezone

from sentry.eventstream.types import EventStreamEventType
from sentry.incidents.models.incident import IncidentStatus, TriggerStatus
from sentry.issues.ingest import save_issue_occurrence
from sentry.issues.occurrence_consumer import _process_message
from sentry.models.activity import Activity
from sentry.models.group import GroupStatus
from sentry.notifications.models.notificationaction import ActionTarget
from sentry.notifications.notification_action.metric_alert_registry.handlers.sentry_app_metric_alert_handler import (
    SentryAppMetricAlertHandler,
)
from sentry.services import nodestore
from sentry.services.eventstore.models import Event, GroupEvent
from sentry.tasks.post_process import post_process_group
from sentry.testutils.cases import SnubaTestCase, TestCase
from sentry.testutils.helpers.datetime import freeze_time
from sentry.types.activity import ActivityType
from sentry.workflow_engine.buffer.batch_client import DelayedWorkflowClient
from sentry.workflow_engine.models import Action, DataConditionGroup
from sentry.workflow_engine.models.data_condition import Condition
from sentry.workflow_engine.processors.workflow import process_workflows
from sentry.workflow_engine.types import ActionInvocation, WorkflowEventData
from tests.sentry.issues.test_occurrence_consumer import get_test_message
from tests.sentry.issues.test_utils import OccurrenceTestMixin
from tests.sentry.notifications.notification_action.test_metric_alert_registry_handlers import (
    MetricAlertHandlerBase,
)


class LateRegressionPostProcessTest(TestCase, SnubaTestCase, OccurrenceTestMixin):
    def _create_issue_platform_event(self) -> GroupEvent:
        event = self.store_event(
            data={"type": "generic", "message": "metric breach"}, project_id=self.project.id
        )
        occurrence_data = self.build_occurrence_data(
            event_id=event.event_id, project_id=self.project.id
        )
        occurrence, group_info = save_issue_occurrence(occurrence_data, event)
        assert group_info is not None
        group_event = event.for_group(group_info.group)
        group_event.occurrence = occurrence
        return group_event

    def _post_process(self, event: GroupEvent) -> None:
        assert event.occurrence is not None
        post_process_group(
            is_new=False,
            is_regression=True,
            is_new_group_environment=False,
            group_id=event.group_id,
            occurrence_id=event.occurrence.id,
            project_id=self.project.id,
            eventstream_type=EventStreamEventType.Generic.value,
        )

    @patch("sentry.workflow_engine.tasks.workflows.process_workflows_event")
    def test_control_regression_reaches_workflow_engine(self, mock_task: MagicMock) -> None:
        event = self._create_issue_platform_event()

        self._post_process(event)

        assert mock_task.apply_async.call_count == 1
        kwargs = mock_task.apply_async.call_args.kwargs["kwargs"]
        assert kwargs["group_state"]["is_regression"] is True

    @patch("sentry.workflow_engine.tasks.workflows.process_workflows_event")
    def test_regression_still_scheduled_when_resolved_before_post_process(
        self, mock_task: MagicMock
    ) -> None:
        event = self._create_issue_platform_event()

        # The resolve status change lands before post_process_group runs for the
        # opening event (the opening path waits on the Snuba commit log first).
        group = event.group
        group.update(status=GroupStatus.RESOLVED, substatus=None)

        self._post_process(event)

        assert mock_task.apply_async.call_count == 1


class LateOpeningPayloadTest(MetricAlertHandlerBase):
    def setUp(self) -> None:
        super().setUp()
        self.sentry_app = self.create_sentry_app(
            name="relay", organization=self.organization, is_alertable=True, verify_install=False
        )
        self.action = self.create_action(
            type=Action.Type.SENTRY_APP,
            integration_id=None,
            config={
                "target_identifier": str(self.sentry_app.id),
                "target_type": ActionTarget.SENTRY_APP.value,
            },
        )
        # The opening event, as the workflow engine would see it for a regression.
        self.opening = WorkflowEventData(
            event=self.group_event,
            group=self.group,
            group_state={
                "id": self.group.id,
                "is_new": False,
                "is_regression": True,
                "is_new_group_environment": False,
            },
            has_escalated=False,
        )

    def _invoke(self) -> dict[str, object]:
        with patch.object(SentryAppMetricAlertHandler, "send_alert") as mock_send_alert:
            SentryAppMetricAlertHandler().invoke_legacy_registry(
                ActionInvocation(
                    event_data=self.opening,
                    action=self.action,
                    detector=self.detector,
                    notification_uuid="00000000-0000-0000-0000-000000000000",
                    workflow_id=self.workflow.id,
                )
            )
        assert mock_send_alert.call_count == 1
        return cast(dict[str, object], mock_send_alert.call_args.kwargs)

    def test_control_opening_sends_critical(self) -> None:
        sent = self._invoke()

        assert sent["metric_issue_context"].new_status == IncidentStatus.CRITICAL  # type: ignore[attr-defined]
        assert sent["trigger_status"] == TriggerStatus.ACTIVE

    def test_late_opening_sends_resolved(self) -> None:
        # Same high-priority opening event, but the group resolved before the
        # action ran.
        self.group.update(status=GroupStatus.RESOLVED, substatus=None)

        sent = self._invoke()

        assert sent["metric_issue_context"].new_status == IncidentStatus.CLOSED  # type: ignore[attr-defined]
        assert sent["trigger_status"] == TriggerStatus.RESOLVED


class LateOpeningWorkflowDispatchTest(MetricAlertHandlerBase):
    """
    Workflow shaped like the customer's: triggers regression_event OR
    issue_resolved_trigger, no action filters, one sentry_app action, frequency 0.
    """

    def setUp(self) -> None:
        super().setUp()
        triggers = self.create_data_condition_group(
            logic_type=DataConditionGroup.Type.ANY_SHORT_CIRCUIT
        )
        for condition in (Condition.REGRESSION_EVENT, Condition.ISSUE_RESOLVED_TRIGGER):
            self.create_data_condition(
                condition_group=triggers, type=condition, comparison=True, condition_result=True
            )
        self.relay_workflow = self.create_workflow(
            name="relay", when_condition_group=triggers, config={"frequency": 0}
        )
        self.create_detector_workflow(detector=self.detector, workflow=self.relay_workflow)
        filters = self.create_data_condition_group(
            logic_type=DataConditionGroup.Type.ANY_SHORT_CIRCUIT
        )
        self.create_workflow_data_condition_group(
            workflow=self.relay_workflow, condition_group=filters
        )
        sentry_app = self.create_sentry_app(
            name="relay", organization=self.organization, is_alertable=True, verify_install=False
        )
        self.relay_action = self.create_action(
            type=Action.Type.SENTRY_APP,
            integration_id=None,
            config={
                "target_identifier": str(sentry_app.id),
                "target_type": ActionTarget.SENTRY_APP.value,
            },
        )
        self.create_data_condition_group_action(condition_group=filters, action=self.relay_action)

        self.opening = WorkflowEventData(
            event=self.group_event,
            group=self.group,
            group_state={
                "id": self.group.id,
                "is_new": False,
                "is_regression": True,
                "is_new_group_environment": False,
            },
            has_escalated=False,
        )

    def _resolve(self) -> WorkflowEventData:
        self.group.update(status=GroupStatus.RESOLVED, substatus=None)
        activity = Activity.objects.create_without_group_action(
            project=self.project, group=self.group, type=ActivityType.SET_RESOLVED.value
        )
        return WorkflowEventData(event=activity, group=self.group)

    def _dispatched(self, event_data: WorkflowEventData, mock_trigger: MagicMock) -> list[object]:
        before = mock_trigger.apply_async.call_count
        process_workflows(
            DelayedWorkflowClient(), event_data, timezone.now(), detector=self.detector
        )
        return [
            c.kwargs["kwargs"]
            for c in mock_trigger.apply_async.call_args_list[before:]
            if c.kwargs["kwargs"]["action_id"] == self.relay_action.id
        ]

    @patch("sentry.workflow_engine.processors.action.trigger_action")
    def test_control_opening_then_resolve(self, mock_trigger: MagicMock) -> None:
        opening = self._dispatched(self.opening, mock_trigger)
        resolve = self._dispatched(self._resolve(), mock_trigger)
        assert (len(opening), len(resolve)) == (1, 1)

    @patch("sentry.workflow_engine.processors.action.trigger_action")
    def test_replayed_opening_has_no_regression_flag(self, mock_trigger: MagicMock) -> None:
        # Same opening event, as post-processed from the consumer replay.
        assert self.opening.group_state is not None
        replayed = dataclasses.replace(
            self.opening, group_state={**self.opening.group_state, "is_regression": False}
        )

        assert self._dispatched(replayed, mock_trigger) == []

    @patch("sentry.workflow_engine.processors.action.trigger_action")
    def test_resolve_then_late_opening(self, mock_trigger: MagicMock) -> None:
        resolve = self._dispatched(self._resolve(), mock_trigger)
        opening = self._dispatched(self.opening, mock_trigger)
        assert (len(resolve), len(opening)) == (1, 1)
        assert opening[0]["event_id"] == self.group_event.event_id


class OccurrenceReplayLosesRegressionTest(TestCase, SnubaTestCase):
    """
    Production runs the occurrence consumer in "parallel" mode, which calls
    _process_message directly; the process_occurrence_group dedupe cache only
    exists in "batched-parallel" mode, so a redelivered message is processed again.
    """

    def _opening_message(self) -> dict[str, object]:
        return get_test_message(self.project.id, fingerprint=["metric-detector"])

    def _resolved_group(self):
        message = self._opening_message()
        result = _process_message(message)
        assert result is not None
        _, group_info = result
        assert group_info is not None and group_info.is_new
        group = group_info.group
        an_hour_ago = timezone.now() - timedelta(hours=1)
        group.update(
            status=GroupStatus.RESOLVED,
            substatus=None,
            active_at=an_hour_ago,
            last_seen=an_hour_ago,
        )
        return group

    @patch("sentry.eventstream.backend.insert")
    def test_replayed_opening_loses_is_regression(self, mock_insert: MagicMock) -> None:
        group = self._resolved_group()
        mock_insert.reset_mock()
        opening = self._opening_message()

        now = timezone.now()
        with freeze_time(now):
            first = _process_message(opening)
        # Production: the replay pod resumed the partition about 2.8s later.
        with freeze_time(now + timedelta(seconds=2.8)):
            replay = _process_message(opening)

        assert first is not None and replay is not None
        assert first[1] is not None and replay[1] is not None
        assert first[1].group.id == replay[1].group.id == group.id
        assert first[1].is_regression is True
        assert replay[1].is_regression is False

        assert [c.kwargs["is_regression"] for c in mock_insert.call_args_list] == [True, False]
        assert all(
            c.kwargs["event"].occurrence.id == opening["id"] for c in mock_insert.call_args_list
        )

        # The stored event comes from the replay: its "received" is later than the
        # regression, which is the signature seen in production.
        stored = nodestore.backend.get(
            Event.generate_node_id(self.project.id, str(opening["event_id"]))
        )
        assert stored is not None
        regression = Activity.objects.get(group=group, type=ActivityType.SET_REGRESSION.value)
        assert stored["received"] > regression.datetime.timestamp()

    @patch("sentry.workflow_engine.tasks.workflows.process_workflows_event")
    def test_only_one_post_process_runs_per_occurrence(self, mock_task: MagicMock) -> None:
        self._resolved_group()
        opening = self._opening_message()
        with patch("sentry.eventstream.backend.insert") as mock_insert:
            _process_message(opening)
            _process_message(opening)
        first_call, replay_call = mock_insert.call_args_list

        def post_process(call) -> None:
            event = call.kwargs["event"]
            post_process_group(
                is_new=call.kwargs["is_new"],
                is_regression=call.kwargs["is_regression"],
                is_new_group_environment=call.kwargs["is_new_group_environment"],
                group_id=event.group_id,
                occurrence_id=event.occurrence.id,
                project_id=self.project.id,
                eventstream_type=EventStreamEventType.Generic.value,
            )

        # The replay's copy is post-processed first; the regression copy then
        # loses the ppg:{occurrence_id}-once lock and is skipped.
        post_process(replay_call)
        post_process(first_call)

        assert mock_task.apply_async.call_count == 1
        group_state = mock_task.apply_async.call_args.kwargs["kwargs"]["group_state"]
        assert group_state["is_regression"] is False
