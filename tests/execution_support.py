"""Injectable test-only executor. Never imports or executes fixture project code."""
from app.execution import PollFrame, REQUIRED_CONTROLS


def group(*, failed=0, passed=1, skipped=0, errors=0, exit_code=None):
    return {'exit_code':exit_code if exit_code is not None else (1 if failed else 0),
            'collected':passed + failed + skipped, 'passed':passed, 'failed':failed, 'skipped':skipped, 'errors':errors}


def finished(target_fail=False, regression_fail=False, stdout=b'MOCK pytest output\n'):
    return PollFrame(stdout=stdout, finished=True, exit_code=1 if target_fail or regression_fail else 0,
                     report={'target':group(failed=int(target_fail), passed=int(not target_fail)),
                             'regression':group(failed=int(regression_fail), passed=int(not regression_fail))})


class FakeClock:
    def __init__(self):
        self.value = 0.0
    def clock(self):
        return self.value
    def sleep(self, seconds):
        self.value += seconds


class MockHandle:
    def __init__(self, frames, *, cleanup_ok=True, poll_error=False, cleanup_error=False, on_poll=None):
        self.frames = iter(frames)
        self.cleanup_ok, self.poll_error, self.cleanup_error = cleanup_ok, poll_error, cleanup_error
        self.on_poll = on_poll
        self.terminated = False
        self.cleaned = False
        self.polls = 0

    def poll(self):
        self.polls += 1
        if self.on_poll:
            self.on_poll()
        if self.poll_error:
            raise OSError('injected execution failure')
        return next(self.frames, PollFrame())

    def terminate(self):
        self.terminated = True

    def cleanup(self):
        self.cleaned = True
        if self.cleanup_error:
            raise OSError('injected cleanup failure')
        return self.cleanup_ok


class MockExecutor:
    evidence = 'MOCK'
    controls = REQUIRED_CONTROLS

    def __init__(self, handles=(), *, open_error=False, orphan_cleanup=True):
        self.handles = iter(handles)
        self.open_error, self.orphan_cleanup = open_error, orphan_cleanup
        self.requests = []
        self.orphan_cleanups = []

    def open(self, request, policy):
        self.requests.append((request, policy))
        if self.open_error:
            raise OSError('injected prepare failure')
        return next(self.handles)

    def cleanup_orphans(self, run_id):
        self.orphan_cleanups.append(run_id)
        return self.orphan_cleanup
