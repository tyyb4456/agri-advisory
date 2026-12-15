"""Fakes shared by the test modules."""


class FakeQueue:
    """Stands in for the Celery broker."""

    def __init__(self):
        self.broken = False
        self.jobs = []

    def replace(self, monkeypatch, *tasks):
        for task in tasks:
            monkeypatch.setattr(task, "delay", self.delay_for(task))
        return self

    def delay_for(self, task):
        def delay(*args, **kwargs):
            if self.broken:
                raise ConnectionError("broker down")
            self.jobs.append((task, args, kwargs))

        return delay

    def work(self):
        """Run everything queued so far, as a worker would."""
        jobs, self.jobs = self.jobs, []
        for task, args, kwargs in jobs:
            task.apply(args=args, kwargs=kwargs)
