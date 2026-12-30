"""Run threads in all possible orders to find race conditions.

The threads are not run in parallel, but only one at a time, and they can only
be switched at certain points: before a lock is acquired, and before and after
an operation of the database.  This way, a run can be repeated exactly, and all
different orders can be tried one after the other.  Only the number of
preemptions is limited, i.e. how often a thread is interrupted although it
could continue, since the number of possible orders grows exponentially.

Optionally, threads can also be switched before every line of some modules.
This does not work reliably with free-threaded Python, since threads can then
lose the function that is used for tracing.
"""

import gc
import sys
from threading import Lock, Thread, get_ident


class Aborted(BaseException):
    """Raised in all threads if none of them can continue."""


class Worker:
    """A thread that is only running when it has been selected."""

    def __init__(self, scheduler, function):
        """Set the initial state."""
        self.scheduler = scheduler
        self.function = function
        self.may_run = Lock()
        self.may_run.acquire()
        self.condition = None  # must be fulfilled before it can continue
        self.finished = False
        self.error = None
        self.thread = Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        """Run the function when the thread is selected."""
        self.may_run.acquire()
        try:
            if self.scheduler.modules:
                sys.settrace(self.trace)
            self.function()
        except Aborted:
            pass
        except BaseException as error:
            self.error = error
        finally:
            sys.settrace(None)
            # objects must not be finalized after the next thread has started
            self.function = None
            self.finished = True
            self.scheduler.switch()

    def trace(self, frame, _event, _arg):
        """Trace all functions in the given modules."""
        if frame.f_code.co_filename in self.scheduler.modules:
            return self.trace_line
        return None

    def trace_line(self, _frame, event, _arg):
        """Allow switching before every line."""
        if event == 'line':
            self.scheduler.switch()
        return self.trace_line

    def is_current(self):
        """Check whether this is called in the thread of this worker."""
        return self.thread.ident == get_ident()

    def can_run(self):
        """Check whether the thread can continue."""
        return not self.finished and (
            self.condition is None or self.condition())


class Scheduler:
    """Run threads in a given order.

    The order is a list with the number of the thread that shall run next for
    every point where threads can be switched.  After these, threads continue
    to run as long as possible.
    """

    current = None  # the scheduler that is running now

    def __init__(self, order=(), modules=()):
        """Set the initial state."""
        self.order = order
        self.modules = modules
        self.workers = []
        self.running = None
        self.steps = []  # tuples (possible threads, last thread, next thread)
        self.aborted = False
        self.is_repeatable = True
        self.all_done = Lock()

    def run(self, functions):
        """Run the functions in threads and return the errors."""
        self.all_done.acquire()
        self.workers = [Worker(self, function) for function in functions]
        Scheduler.current = self
        try:
            self.switch()
            if not self.all_done.acquire(timeout=60):
                raise RuntimeError("The scheduler hangs.")
            for worker in self.workers:
                worker.thread.join(60)
        finally:
            Scheduler.current = None
        if not self.is_repeatable:
            raise RuntimeError("The order cannot be repeated.")
        return [worker.error for worker in self.workers if worker.error]

    def switch(self):
        """Select the next thread and wait until it is our turn again."""
        if self.aborted:
            return
        last = self.running
        possible = [number for number, worker in enumerate(self.workers)
                    if worker.can_run()]
        if not possible:
            self.running = None
            if all(worker.finished for worker in self.workers):
                self.all_done.release()
            else:
                self.abort(last)
            return
        step = len(self.steps)
        if step < len(self.order):
            number = self.order[step]
            if number not in possible:
                self.is_repeatable = False
                self.abort(last)
                return
        else:
            number = self.choose(possible, last)
        self.steps.append((possible, last, number))
        if number == last:
            return
        self.running = number
        self.workers[number].may_run.release()
        if last is not None:
            worker = self.workers[last]
            if not worker.finished:
                worker.may_run.acquire()
                if self.aborted:
                    raise Aborted

    def choose(self, possible, last):
        """Choose the next thread if this has not been predetermined."""
        return last if last in possible else possible[0]

    def abort(self, last):
        """Stop all threads, called by the thread with the given number."""
        self.aborted = True
        last_worker = None if last is None else self.workers[last]
        for worker in self.workers:
            if not worker.finished and worker is not last_worker:
                worker.may_run.release()
        self.all_done.release()
        if last_worker and not last_worker.finished:
            raise Aborted

    def wait_until(self, condition):
        """Let other threads run until the given condition is fulfilled."""
        worker = self.workers[self.running]
        worker.condition = condition
        try:
            self.switch()
        finally:
            worker.condition = None


def get_scheduler():
    """Get the scheduler if the current thread is controlled by it."""
    scheduler = Scheduler.current
    if scheduler:
        number = scheduler.running
        if number is not None and scheduler.workers[number].is_current():
            return scheduler
    return None


def switch():
    """Allow switching to another thread at this point."""
    scheduler = get_scheduler()
    if scheduler:
        scheduler.switch()


def wait_until(condition):
    """Let other threads run until the given condition is fulfilled."""
    scheduler = get_scheduler()
    if scheduler and not scheduler.aborted and not condition():
        scheduler.wait_until(condition)


class SwitchingCondition:
    """A replacement for Condition and RLock that can switch threads."""

    def __init__(self, _lock=None):
        """Set the initial state."""
        self.owner = None
        self.depth = 0
        self.waiting = []

    @staticmethod
    def get_thread():
        """Get the number of the current thread."""
        scheduler = get_scheduler()
        return scheduler.running if scheduler else None

    def acquire(self):
        """Acquire the lock, possibly after switching threads."""
        switch()
        self.wait_for_lock()
        return True

    def release(self):
        """Release the lock."""
        self.depth -= 1

    def wait_for_lock(self):
        """Wait until the lock can be acquired."""
        thread = self.get_thread()
        wait_until(lambda: not self.depth or self.owner == thread)
        self.owner = thread
        self.depth += 1

    def __enter__(self):
        """Acquire the lock."""
        self.acquire()

    def __exit__(self, *_exc):
        """Release the lock."""
        self.release()

    def wait(self):
        """Release the lock and wait until notified."""
        thread, depth = self.owner, self.depth
        notified = []
        self.waiting.append(notified)
        self.depth = 0
        wait_until(lambda: notified and not self.depth)
        self.owner, self.depth = thread, depth

    def notify(self, number=1):
        """Notify the given number of threads."""
        for notified in self.waiting[:number]:
            notified.append(True)
        del self.waiting[:number]

    def notify_all(self):
        """Notify all threads."""
        self.notify(len(self.waiting))


def get_preemptions(steps):
    """Count how many threads were interrupted that could have continued."""
    return sum(last in possible and last != number
               for possible, last, number in steps)


def explore(run, max_preemptions, modules=(), first_order=()):
    """Try all orders with the given maximum number of preemptions.

    The given function is called with a new scheduler for every order.
    Returns the number of different orders that have been tried.
    """
    # finalizers must not be run while switching threads
    gc_enabled = gc.isenabled()
    gc.disable()
    try:
        return _explore(run, max_preemptions, modules, first_order)
    finally:
        if gc_enabled:
            gc.enable()


def _explore(run, max_preemptions, modules, first_order):
    orders = [list(first_order)]
    count = 0
    while orders:
        order = orders.pop()
        scheduler = Scheduler(order, modules)
        run(scheduler)
        count += 1
        if not count % 500:
            gc.collect()
        steps = scheduler.steps
        numbers = [step[2] for step in steps]
        preemptions = get_preemptions(steps[:len(order)])
        for i in range(len(order), len(steps)):
            possible, last, number = steps[i]
            # up to this step, only the default order has been used
            if preemptions + (last in possible) <= max_preemptions:
                orders.extend(
                    [*numbers[:i], other]
                    for other in possible if other != number)
    return count
