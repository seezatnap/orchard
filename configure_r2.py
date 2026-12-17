"""Interactive R2 setup and non-destructive connectivity check."""

import argparse
import getpass
import os
import secrets
import sys
from pathlib import Path

from storage import ERRORS, Store, settings


def verify(store):
    """Exercise the bucket permissions on a new, random probe key only."""
    store.require()
    s3 = store.client
    params = store.params("probe-" + secrets.token_hex(24))
    probe = secrets.token_bytes(32)
    upload = s3.create_multipart_upload(**params)["UploadId"]
    try:
        part = s3.upload_part(**params, UploadId=upload, PartNumber=1, Body=probe)
        s3.complete_multipart_upload(
            **params,
            UploadId=upload,
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
        )
    except ERRORS:
        s3.abort_multipart_upload(**params, UploadId=upload)
        raise
    try:
        with s3.get_object(**params)["Body"] as body:
            if body.read() != probe:
                raise ValueError("R2 returned different test bytes")
    finally:
        s3.delete_object(**params)


def main():
    parser = argparse.ArgumentParser(
        description="Check a private R2 bucket with a temporary 32-byte object."
    )
    parser.add_argument(
        "--check", action="store_true", help="Verify existing configuration"
    )
    args = parser.parse_args()
    target = Path(".env.r2")
    if args.check:
        config = settings()
        if not config:
            sys.exit("No R2 configuration found")
    else:
        if target.exists() or settings():
            sys.exit("R2 is already configured. Use --check to verify it.")
        print(
            "Use an existing private bucket and its Object Read & Write S3 credentials."
        )
        config = {
            "ACCOUNT_ID": input("Cloudflare account ID: ").strip(),
            "BUCKET": input("Bucket name: ").strip(),
            "ACCESS_KEY_ID": getpass.getpass("Access key ID: ").strip(),
            "SECRET_ACCESS_KEY": getpass.getpass("Secret access key: ").strip(),
        }
    verify(Store(config))
    print("Multipart write, read and deletion verified.")
    if not args.check:
        with os.fdopen(
            os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            for name, value in config.items():
                f.write(f"ORCHARD_R2_{name}={value}\n")
        print(
            "Saved .env.r2. Configure bucket CORS for the dashboard origin and restart the coordinator."
        )


if __name__ == "__main__":
    try:
        main()
    except ERRORS as e:
        sys.exit(
            f"R2 check failed ({type(e).__name__}). Verify the account, bucket and token permissions."
        )
    except (ValueError, OSError) as e:
        sys.exit(str(e))
