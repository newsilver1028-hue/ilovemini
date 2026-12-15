"""Write review or training data locally, never replacing an existing file."""
import os
from contextlib import contextmanager
from tempfile import NamedTemporaryFile

from django.core.management.base import CommandError


@contextmanager
def private_output(target):
    try:
        # Mode 0600 in the same directory. Link only after the whole file is ready.
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent) as draft:
            yield draft
            draft.flush()
            os.fsync(draft.fileno())
            os.link(draft.name, target)
    except FileExistsError:
        raise CommandError("기존 파일을 덮어쓸 수 없습니다.") from None
    except OSError:
        raise CommandError("입력 파일 또는 출력 경로를 확인해 주세요.") from None
