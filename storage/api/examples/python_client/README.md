# Python client examples

Small Python programs that call the Storage API over REST and gRPC. `docs/client_example.md` walks through their code;
this page explains how to run them. Every example prints what it did and exits with a non-zero code when the call
fails, so scripts and CI can rely on the exit code.

| Example | What it does |
|---|---|
| `rest_simple.py <address>` | Stat a data object (`HEAD /fileobject/by-address/...`) and print its metadata |
| `rest_upload.py <address> <file> [--upload-preference body\|redirect\|multipart]` | Upload a file, following a redirect or multipart instruction when the service sends one |
| `rest_download.py <address> <output> [--download-preference body\|redirect]` | Download a data object into a file, from the response body or the redirect target |
| `rest_list.py <folder address> [--stat] [--max-page-size N]` | List a folder, page by page, optionally with the metadata of each data object |
| `rest_delete.py <address>` | Delete a data object |
| `grpc_simple.py <address>` | Stat a data object (`FileObjectService.Stat`) and print its size |
| `grpc_upload.py <address> <file> [--upload-preference body\|redirect\|multipart]` | Upload a file over the `Write` stream, or by redirect or multipart upload |
| `grpc_download.py <address> <output> [--download-preference body\|redirect]` | Download a data object with `ReadFromAddress` |
| `grpc_list.py <folder address> [--stat]` | List a folder with `FileFolderService.List` or `ListStat` |
| `grpc_delete.py <address>` | Delete a data object |
| `run_examples.sh` | Run all of the above end to end against a running service (see below) |

`utils.py` holds the endpoints and the helpers the examples share. Without `--upload-preference` or
`--download-preference` the service chooses the method. Every REST example also takes `--server-address <API root>`
(see [Endpoints](#endpoints)).

## Prerequisites

- Python 3.10, 3.11 or 3.12 for the client examples alone. The environment below also installs the local
  filesystem service example, which requires Python 3.11 or later, so create it with Python 3.11 or 3.12.
- The packages in `requirements.txt` (`grpcio`, `grpcio-tools`, `requests`).
- For the gRPC examples, the Python stubs generated from the Storage API protos, importable as
  `nvidia.omniverse.storage...`. The local filesystem service example ships them, so installing it is enough.
  Otherwise generate them as `docs/client_example.md` describes and put the output directory on `PYTHONPATH`.
- A running Storage API service. The commands below use the local filesystem service example
  (`filesystem_example/` in the published Storage API).

For example, from the directory containing `filesystem_example/` and `examples/`:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r examples/python_client/requirements.txt ./filesystem_example

mkdir -p /tmp/storage-api-data
local-filesystem-service filesystem --static-dir /tmp/storage-api-data &
```

The service listens for REST on port 8011 and for gRPC on port 50051, and serves resource addresses below
`file-storage://fileservice`.

## Endpoints

The examples read the endpoints from these environment variables:

| Variable | Default | Used by |
|---|---|---|
| `TEST_STORAGE_API_REST_ENDPOINT` | `http://localhost:8011` | `rest_*.py` |
| `TEST_STORAGE_API_GRPC_ENDPOINT` | `localhost:50051` | `grpc_*.py` |

The REST examples call the API below its root, `<API root>/fileobject/...` and `<API root>/filefolder/...`. The API
root defaults to `<REST endpoint>/v1alpha`, where the local filesystem service example serves the v1alpha API; every
REST example takes `--server-address <API root>` for another version or a service that mounts the API elsewhere. The
minimal service from `docs/service_example.md` (`examples/python_service/rest_filesystem_service.py`), for instance,
serves plain paths below its static directory with the API at the root of the endpoint:

```bash
python examples/python_client/rest_simple.py --server-address http://localhost:8011 test.txt
```

## Running the examples

With the filesystem example running as above, from the same directory:

```bash
echo "Hello, Storage API" > hello.txt

python examples/python_client/rest_upload.py file-storage://fileservice/examples/hello.txt hello.txt
python examples/python_client/rest_simple.py file-storage://fileservice/examples/hello.txt
python examples/python_client/rest_download.py file-storage://fileservice/examples/hello.txt hello-rest.txt --download-preference redirect
python examples/python_client/rest_list.py file-storage://fileservice/examples --stat

python examples/python_client/grpc_upload.py file-storage://fileservice/examples/hello-grpc.txt hello.txt --upload-preference multipart
python examples/python_client/grpc_simple.py file-storage://fileservice/examples/hello-grpc.txt
python examples/python_client/grpc_download.py file-storage://fileservice/examples/hello-grpc.txt hello-grpc.txt
python examples/python_client/grpc_list.py file-storage://fileservice/examples

python examples/python_client/rest_delete.py file-storage://fileservice/examples/hello.txt
python examples/python_client/grpc_delete.py file-storage://fileservice/examples/hello-grpc.txt
```

The output looks similar to this (identities and timestamps differ):

```text
Running stat on file-storage://fileservice/examples/hello.txt
{'data_object_size': 19, 'last_modified_timestamp': '2026-12-22T10:00:00.000000+00:00', 'native_metadata': {}}
Downloading via redirect...
finished writing to file hello-rest.txt
data object; address='file-storage://fileservice/examples/hello.txt', identity='file-storage-id://fileservice/...', size=19, last_modified='2026-12-22T10:00:00.000000+00:00'
file-storage://fileservice/examples/hello-grpc.txt: size 19
Found file-storage://fileservice/examples/hello-grpc.txt, downloading 19 bytes
Done downloading via grpc, file hello-grpc.txt written!
data object; address='file-storage://fileservice/examples/hello-grpc.txt'
data object; address='file-storage://fileservice/examples/hello.txt'
Done deleting via rest, file file-storage://fileservice/examples/hello.txt!
Done deleting via grpc, file file-storage://fileservice/examples/hello-grpc.txt!
```

A failing call prints the error on stderr and exits with 1, for example a stat of a data object that does not exist:

```text
$ python examples/python_client/grpc_simple.py file-storage://fileservice/examples/missing.txt
Failed to stat file-storage://fileservice/examples/missing.txt: <_InactiveRpcError of RPC that terminated with:
	status = StatusCode.NOT_FOUND
	...
$ echo $?
1
```

## Smoke test of all examples

`run_examples.sh` runs every example against an already running service: in a new folder with a unique name below the
resource base, it uploads a 1 MiB file over REST and gRPC by body, redirect, multipart and the service's choice, stats
each upload, lists the folder (with and without stat), downloads each upload by body, redirect and the service's choice
and compares the bytes with `cmp`, deletes the uploads and checks that a stat then fails with not found. It prints
`PASS` or `FAIL` for each step and a summary, and exits with 1 when a step failed (2 when the environment or the service
is not ready), so it also serves as a smoke test in CI.

With the filesystem example running as above, run it from the same directory (it finds the examples next to itself, so
any working directory works):

```bash
bash examples/python_client/run_examples.sh
```

```text
Python client examples against REST http://localhost:8011 and gRPC localhost:50051
Test folder: file-storage://fileservice/python-client-examples-20261222100000-12345-678
PASS rest upload (body) file-storage://fileservice/python-client-examples-20261222100000-12345-678/rest-upload-body.bin
PASS rest stat file-storage://fileservice/python-client-examples-20261222100000-12345-678/rest-upload-body.bin
...
PASS grpc stat fails after delete file-storage://fileservice/python-client-examples-20261222100000-12345-678/grpc-upload-default.bin

Summary: 60 passed, 0 failed
RESULT: PASS
```

Besides the endpoint variables above, it reads:

| Variable | Default | Meaning |
|---|---|---|
| `TEST_STORAGE_API_RESOURCE_BASE` | `file-storage://fileservice` | Writable folder address the test folder is created in |
| `PYTHON` | `python`, else `python3` | Interpreter with `requirements.txt` and the generated stubs installed |
| `WAIT_FOR_SERVICE_SECONDS` | `30` | How long to wait for the service to accept connections |

The data objects are deleted at the end; a service that keeps the history of deleted data objects, like the filesystem
example, keeps their old versions.
