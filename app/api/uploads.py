# app/api/uploads.py

from fastapi import HTTPException, UploadFile

CHUNK_BYTES = 64 * 1024


async def read_limited(upload: UploadFile, limit: int, message: str) -> bytes:
    """
    Read an upload in chunks and answer 413 as soon as it passes the limit.

    Starlette has already saved the upload to a temporary file by now, so this
    limits memory, not the upload itself. A proxy limit is needed for that.
    """
    data = bytearray()
    while chunk := await upload.read(CHUNK_BYTES):
        data += chunk
        if len(data) > limit:
            raise HTTPException(status_code=413, detail=message)
    return bytes(data)
