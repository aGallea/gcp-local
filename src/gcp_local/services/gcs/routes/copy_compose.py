from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

from gcp_local.core.state_hub import StateHub
from gcp_local.services.gcs.errors import error_response
from gcp_local.services.gcs.events import publish_finalize
from gcp_local.services.gcs.ids import (
    GenerationCounter,
    compute_crc32c_b64,
    compute_md5_b64,
    rfc3339_now,
)
from gcp_local.services.gcs.models import ObjectRecord
from gcp_local.services.gcs.preconditions import (
    PreconditionFailed,
    Preconditions,
    evaluate_preconditions,
)
from gcp_local.services.gcs.routes._serialize import object_to_api_dict
from gcp_local.services.gcs.storage import (
    BucketNotFound,
    GcsStorage,
    ObjectCollision,
    ObjectNotFound,
)


class _RewriteBody(BaseModel):
    # Extra fields are kept, so that any field at all makes the body count as not empty.
    model_config = ConfigDict(extra="allow", alias_generator=to_camel)

    content_type: str | None = None
    content_encoding: str | None = None
    content_language: str | None = None
    content_disposition: str | None = None
    cache_control: str | None = None
    metadata: dict[str, str | None] | None = None

    def read_metadata(self) -> dict[str, Any] | None:
        """The metadata for the target, or None when it comes from the source."""
        if not self.model_fields_set:
            return None
        fields = self.model_dump(include=set(_RewriteBody.model_fields), exclude_none=True)
        if self.metadata is not None:
            fields["metadata"] = {k: v for k, v in self.metadata.items() if v is not None}
        return fields


def register_copy_compose_routes(
    router: APIRouter,
    *,
    storage: GcsStorage,
    state_hub: StateHub | None,
    generations: GenerationCounter,
) -> None:
    async def copy(
        src: tuple[str, str],
        dst: tuple[str, str],
        *,
        metadata: dict[str, Any] | None = None,
        preconditions: Preconditions | None = None,
    ) -> ObjectRecord | JSONResponse:
        src_bucket, src_name = src
        dst_bucket, dst_name = dst
        try:
            src_record = await storage.get_object(src_bucket, src_name)
            src_bytes = await storage.get_object_bytes(src_bucket, src_name)
        except BucketNotFound:
            return error_response(404, "notFound", f"bucket {src_bucket!r} not found")
        except ObjectNotFound:
            return error_response(404, "notFound", f"object {src_name!r} not found")

        if preconditions is not None:
            try:
                current = await storage.get_object(dst_bucket, dst_name)
            except BucketNotFound:
                return error_response(404, "notFound", f"bucket {dst_bucket!r} not found")
            except ObjectNotFound:
                current = None
            try:
                evaluate_preconditions(preconditions, current=current)
            except PreconditionFailed as e:
                return error_response(412, "conditionNotMet", str(e))

        now = rfc3339_now()
        if metadata is None:
            metadata = {
                "content_type": src_record.content_type,
                "content_encoding": src_record.content_encoding,
                "content_language": src_record.content_language,
                "content_disposition": src_record.content_disposition,
                "cache_control": src_record.cache_control,
                "metadata": dict(src_record.metadata),
            }
        dst_record = ObjectRecord(
            bucket=dst_bucket,
            name=dst_name,
            size=src_record.size,
            generation=generations.next(dst_bucket),
            metageneration=1,
            md5_hash=src_record.md5_hash,
            crc32c=src_record.crc32c,
            time_created=now,
            updated=now,
            **metadata,
        )
        try:
            await storage.put_object(dst_record, src_bytes)
        except BucketNotFound:
            return error_response(404, "notFound", f"bucket {dst_bucket!r} not found")
        except ObjectCollision as e:
            return error_response(409, "conflict", str(e))
        await publish_finalize(state_hub, dst_record)
        return dst_record

    @router.post("/storage/v1/b/{src_bucket}/o/{src_name}/copyTo/b/{dst_bucket}/o/{dst_name:path}")
    async def copy_object(
        src_bucket: str,
        src_name: str,
        dst_bucket: str,
        dst_name: str,
        request: Request,
    ) -> JSONResponse:
        copied = await copy((src_bucket, src_name), (dst_bucket, dst_name))
        if isinstance(copied, JSONResponse):
            return copied
        return JSONResponse(object_to_api_dict(copied, str(request.base_url)))

    @router.post(
        "/storage/v1/b/{src_bucket}/o/{src_name:path}/rewriteTo/b/{dst_bucket}/o/{dst_name:path}"
    )
    async def rewrite_object(
        src_bucket: str,
        src_name: str,
        dst_bucket: str,
        dst_name: str,
        request: Request,
        ifGenerationMatch: int | None = None,
        ifGenerationNotMatch: int | None = None,
        ifMetagenerationMatch: int | None = None,
        ifMetagenerationNotMatch: int | None = None,
    ) -> JSONResponse:
        try:
            body = _RewriteBody.model_validate_json(await request.body() or b"{}")
        except ValidationError as e:
            return error_response(400, "invalid", f"request body: {e.errors()[0]['msg']}")
        copied = await copy(
            (src_bucket, src_name),
            (dst_bucket, dst_name),
            metadata=body.read_metadata(),
            preconditions=Preconditions(
                if_generation_match=ifGenerationMatch,
                if_generation_not_match=ifGenerationNotMatch,
                if_metageneration_match=ifMetagenerationMatch,
                if_metageneration_not_match=ifMetagenerationNotMatch,
            ),
        )
        if isinstance(copied, JSONResponse):
            return copied
        # Always done in one call, so there is never a rewriteToken to continue with.
        return JSONResponse(
            {
                "kind": "storage#rewriteResponse",
                "totalBytesRewritten": str(copied.size),
                "objectSize": str(copied.size),
                "done": True,
                "resource": object_to_api_dict(copied, str(request.base_url)),
            }
        )

    @router.post("/storage/v1/b/{bucket}/o/{name}/compose")
    async def compose_object(
        bucket: str,
        name: str,
        request: Request,
    ) -> JSONResponse:
        body = await request.json()
        sources = body.get("sourceObjects", [])
        if len(sources) > 32:
            return error_response(400, "invalid", "compose accepts at most 32 sources")
        if not sources:
            return error_response(400, "invalid", "compose requires at least one source")

        buffers: list[bytes] = []
        for src in sources:
            src_name = src.get("name")
            if not src_name:
                return error_response(400, "invalid", "source object missing name")
            try:
                chunk = await storage.get_object_bytes(bucket, src_name)
            except BucketNotFound:
                return error_response(404, "notFound", f"bucket {bucket!r} not found")
            except ObjectNotFound:
                return error_response(404, "notFound", f"object {src_name!r} not found")
            buffers.append(chunk)

        combined = b"".join(buffers)
        dest_meta = body.get("destination", {})
        now = rfc3339_now()
        record = ObjectRecord(
            bucket=bucket,
            name=name,
            size=len(combined),
            generation=generations.next(bucket),
            metageneration=1,
            content_type=dest_meta.get("contentType", "application/octet-stream"),
            md5_hash=compute_md5_b64(combined),
            crc32c=compute_crc32c_b64(combined),
            time_created=now,
            updated=now,
            metadata=dest_meta.get("metadata", {}),
        )
        try:
            await storage.put_object(record, combined)
        except ObjectCollision as e:
            return error_response(409, "conflict", str(e))
        await publish_finalize(state_hub, record)
        return JSONResponse(object_to_api_dict(record, str(request.base_url)))
