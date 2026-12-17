from app.core.config import get_settings


class MinIOArtifactStorage:
    """S3-compatible artifact and cold-checkpoint storage backed by MinIO."""

    def __init__(self) -> None:
        self.settings = get_settings()
        import aioboto3

        self.session = aioboto3.Session()

    async def ensure_buckets(self) -> None:
        for bucket in (
            self.settings.minio_bucket_artifacts,
            self.settings.minio_bucket_backups,
        ):
            async with self.session.client(
                "s3",
                endpoint_url=self.settings.minio_endpoint,
                aws_access_key_id=self.settings.minio_access_key,
                aws_secret_access_key=self.settings.minio_secret_key,
            ) as s3:
                existing = {b["Name"] for b in (await s3.list_buckets()).get("Buckets", [])}
                if bucket not in existing:
                    await s3.create_bucket(Bucket=bucket)

    async def upload_bytes(self, key: str, data: bytes, bucket: str | None = None) -> str:
        target_bucket = bucket or self.settings.minio_bucket_artifacts
        async with self.session.client(
            "s3",
            endpoint_url=self.settings.minio_endpoint,
            aws_access_key_id=self.settings.minio_access_key,
            aws_secret_access_key=self.settings.minio_secret_key,
        ) as s3:
            await s3.put_object(Bucket=target_bucket, Key=key, Body=data)
        return f"s3://{target_bucket}/{key}"
