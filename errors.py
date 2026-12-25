class TaskFailure(Exception):
    pass


class TaskRejected(TaskFailure):
    pass


class SpecFix(TaskFailure):
    pass