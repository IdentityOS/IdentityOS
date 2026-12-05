"""Host-local process ownership for persisted Executive tasks.

Kernel locks disappear on process death. They are not outcome receipts and do
not authorize replay of an interrupted external effect.
"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


@contextmanager
def lease(store, identity_id, key, *, blocking=False):
    storage=getattr(store,'_storage',None)
    root=getattr(storage,'root',None)
    if root is None:
        yield True
        return
    import fcntl
    directory=Path(root)/'.identityos/executive-locks'
    directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    name=sha256((identity_id+'\0'+key).encode()).hexdigest()+'.lock'
    with (directory/name).open('a') as handle:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:yield True
        finally:fcntl.flock(handle,fcntl.LOCK_UN)
