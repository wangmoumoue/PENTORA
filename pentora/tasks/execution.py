"""Temporary execution interfaces used by the task manager."""


class TemporaryAgent:
    def fingerprint(self, task_id: int) -> None:
        # TODO: Agent fingerprinting.
        pass

    def seed_first_intent(self, task_id: int) -> None:
        # TODO: Agent creation of the initial Intent.
        pass

    def create_goals(self, task_id: int) -> None:
        # TODO: Agent goal decomposition.
        pass

    def seed(self, task_id: int) -> None:
        # TODO: Initial task seed handoff.
        pass

    def cancel_chat(self, task_id: int) -> None:
        # TODO: Cancel the active Main Agent turn.
        pass


class TemporaryEngine:
    def ready_for(self, task_id: int) -> bool:
        # TODO: Resolve runtime readiness. The temporary engine accepts task IDs.
        return True

    def run(self, task_id: int) -> None:
        # TODO: Start the Engine runtime.
        pass

    def pause(self, task_id: int) -> None:
        # TODO: Pause the Engine runtime.
        pass

    def resume(self, task_id: int) -> None:
        # TODO: Resume the Engine runtime.
        pass

    def resume_planning(self, task_id: int) -> None:
        # TODO: Reset planner recovery state and notify the planner.
        pass

    def notify_goal(self, task_id: int) -> None:
        # TODO: Notify the planner of a manually changed goal.
        pass

    def refresh_deadline(self, task_id: int) -> None:
        # TODO: Refresh the Engine's deadline notification.
        pass

    def cancel(self, task_id: int) -> None:
        # TODO: Cancel runtime work and release execution resources.
        pass
