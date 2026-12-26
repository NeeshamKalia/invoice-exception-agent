from .config import ROOT, settings

LOCAL = ROOT / ".files"


def _s3():
    import boto3

    return boto3.client("s3")


def put(key: str, data: bytes) -> None:
    """`key` is always a SHA-256 hex digest that we computed, never a client file name."""
    if bucket := settings().s3_bucket:
        _s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/pdf",
                         ServerSideEncryption="aws:kms")
    else:
        LOCAL.mkdir(exist_ok=True)
        (LOCAL / key).write_bytes(data)


def get(key: str) -> bytes:
    if bucket := settings().s3_bucket:
        return _s3().get_object(Bucket=bucket, Key=key)["Body"].read()
    return (LOCAL / key).read_bytes()
