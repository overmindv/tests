from __future__ import annotations

import os
from hashlib import sha256
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from src.api.gateway import AuthContext
    from src.api.graphql_client import GraphQLClient

_FILE_FIELDS = "id ownerUserId visibility status sizeBytes publicUrl"
_PDF = "application/pdf"


class MediaFile(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: str
    ownerUserId: str
    visibility: str
    status: str
    sizeBytes: int
    publicUrl: str


class MediaGateway:
    def __init__(self, gql: GraphQLClient) -> None:
        self._gql = gql

    def upload_attachment(self, actor: AuthContext, filename: str, content: bytes) -> MediaFile:
        self._require_isolated_stack()
        upload = self._gql.execute(
            "CreateMediaUpload",
            """
            mutation CreateMediaUpload($input: CreateMediaUploadInput!) {
              createMediaUpload(input: $input) { fileId mode url fields { name value } }
            }
            """,
            {"input": {
                "originalName": filename,
                "contentType": _PDF,
                "sizeBytes": len(content),
                "checksumSha256": sha256(content).hexdigest(),
                "purpose": "attachment",
                "visibility": "private",
            }},
            token=actor.token,
            capture_body=False,
        )["createMediaUpload"]
        if upload["mode"] != "single":
            raise RuntimeError("Expected a single upload for the PDF fixture")
        url = _fixture_url(upload["url"], "media-quarantine")
        fields = {field["name"]: field["value"] for field in upload["fields"]}
        with requests.Session() as session:
            session.trust_env = False
            try:
                response = session.post(
                    url, data=fields, files={"file": (filename, content, _PDF)},
                    timeout=(3, 10), allow_redirects=False, stream=True,
                )
                with response:
                    if response.status_code not in (200, 201, 204):
                        raise RuntimeError(f"Media fixture upload returned HTTP {response.status_code}")
            except requests.RequestException:
                raise RuntimeError("Media fixture upload failed") from None
        data = self._gql.execute(
            "CompleteMediaUpload",
            f"mutation CompleteMediaUpload($input: CompleteMediaUploadInput!) {{"
            f" completeMediaUpload(input: $input) {{ {_FILE_FIELDS} }} }}",
            {"input": {"fileId": upload["fileId"]}},
            token=actor.token,
            capture_body=False,
        )
        return MediaFile.model_validate(data["completeMediaUpload"])

    def file(self, actor: AuthContext, file_id: str) -> MediaFile:
        data = self._gql.execute(
            "MediaFile", f"query MediaFile($id: ID!) {{ mediaFile(id: $id) {{ {_FILE_FIELDS} }} }}",
            {"id": file_id}, token=actor.token, capture_body=False,
        )
        return MediaFile.model_validate(data["mediaFile"])

    def my_files(self, actor: AuthContext) -> list[MediaFile]:
        data = self._gql.execute(
            "MyMediaFiles", f"query MyMediaFiles {{ myMediaFiles {{ items {{ {_FILE_FIELDS} }} }} }}",
            token=actor.token, capture_body=False,
        )
        return [MediaFile.model_validate(item) for item in data["myMediaFiles"]["items"]]

    def matches_original(self, actor: AuthContext, file_id: str, expected: bytes) -> bool:
        self._require_isolated_stack()
        data = self._gql.execute(
            "MediaDownload", "query MediaDownload($id: ID!) { mediaDownloadUrl(fileId: $id) { url } }",
            {"id": file_id}, token=actor.token, capture_body=False,
        )
        url = _fixture_url(data["mediaDownloadUrl"]["url"], "media")
        with requests.Session() as session:
            session.trust_env = False
            try:
                with session.get(url, timeout=(3, 10), allow_redirects=False, stream=True) as response:
                    if response.status_code != 200:
                        raise RuntimeError(f"Media fixture download returned HTTP {response.status_code}")
                    downloaded = bytearray()
                    for chunk in response.iter_content(chunk_size=len(expected) + 1):
                        if len(downloaded) + len(chunk) > len(expected):
                            return False
                        downloaded.extend(chunk)
                    return downloaded == expected
            except requests.RequestException:
                raise RuntimeError("Media fixture download failed") from None

    def _require_isolated_stack(self) -> None:
        if os.getenv("GRADED_E2E") != "1" or self._gql.base_url != "http://api-gateway:8081":
            raise RuntimeError("Media uploads and downloads require the isolated graded stack")


def _fixture_url(value: str, bucket: str) -> str:
    try:
        url = urlsplit(value)
    except ValueError:
        raise RuntimeError("Unexpected URL for the Media fixture") from None
    if url.scheme != "http" or url.netloc != "minio:9000" or url.fragment:
        raise RuntimeError("Unexpected URL for the Media fixture")
    if url.path.split("/")[1:2] != [bucket]:
        raise RuntimeError("Unexpected bucket for the Media fixture")
    return value
