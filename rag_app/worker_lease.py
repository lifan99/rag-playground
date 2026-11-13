"""A duplicate service-lock descriptor owned by the actual submitted work.

The service owner must serialize duplicate() against closing its descriptor.
Keep the lease in the submitted function's arguments and close it in that
function's finally block, never in the request's cancellation handler.
"""
import os
import threading
import weakref


class _OwnedDescriptor:
    def __init__(self):
        self.descriptor = None
        self.lock = threading.Lock()

    def close(self):
        with self.lock:
            descriptor, self.descriptor = self.descriptor, None
            if descriptor is not None:
                # Do not retry a failed close: its number may already have
                # been reused. Never issue LOCK_UN on this shared lock.
                os.close(descriptor)


class WorkerLockLease:
    __slots__ = ('_finalizer', '__weakref__')

    @classmethod
    def duplicate(cls, descriptor):
        lease = cls()
        owned = _OwnedDescriptor()
        try:
            owned.descriptor = os.dup(descriptor)
            os.set_inheritable(owned.descriptor, False)
            # The callback retains only the descriptor owner, not the lease.
            # The extra close-once owner also covers an exception while the
            # finalizer is being registered, after registration took effect.
            lease._finalizer = weakref.finalize(lease, owned.close)
            lease._finalizer.atexit = False
            return lease
        except BaseException:
            finalizer = getattr(lease, '_finalizer', None)
            if finalizer is not None:
                finalizer()
            else:
                owned.close()
            raise

    def close(self):
        """Release exactly once, through the same path used after GC."""
        self._finalizer()
