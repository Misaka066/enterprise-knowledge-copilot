# MinerU parser service

This service isolates the optional MinerU runtime from the main backend image.
The backend submits a PDF or image to `/v1/parse-jobs`, polls the job, and
receives canonical blocks/assets. The image installs `mineru[pipeline]` while
pinning the official CPU-only `torch`/`torchvision` wheels, so the local
pipeline works on a CPU host without pulling CUDA, vLLM, or FlashInfer. Set
`MINERU_BACKEND=pipeline` for local inference or `MINERU_BACKEND=remote` with
`MINERU_REMOTE_URL` for a remote VLM endpoint; the optional VLM is deliberately
not installed in this service image.

The `pdftext` compatibility pin is intentional for MinerU 3.4.0: newer
`pdftext` releases changed the `PageChars` API used by the pipeline.

The wrapper intentionally records only request metadata and errors. Temporary
input/output files are removed after each job. Small JSON/layout and visual
artifacts are transferred inline with a SHA-256 so the backend can materialize
them under the document-version directory; oversized artifacts remain a
diagnostic reference and are not silently treated as local files.
