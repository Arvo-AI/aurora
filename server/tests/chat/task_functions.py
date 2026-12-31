"""The function a Celery task was made from, for tests that call it directly.

CI has no Celery: there it is a stub and a task is a mock, whose function is what
the stub's decorator was called with. With Celery installed the task keeps it.
"""

from unittest.mock import Mock

from celery_config import celery_app


def task_function(module, name):
    """The function behind the task *name* of *module* (the copy the test patches)."""
    task = getattr(module, name)
    if not isinstance(task, Mock):
        # As written: a bound task's function still takes the task first.
        return getattr(task.run, "__func__", task.run)
    for call in celery_app.task.return_value.call_args_list:
        function = call.args[0] if call.args else None
        if getattr(function, "__name__", "") == name and function.__globals__ is vars(module):
            return function
    raise AssertionError(f"{name} was not registered as a task")
