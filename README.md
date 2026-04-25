# Backend — Perisai Lambda API

Python AWS Lambda function deployed with AWS SAM. Receives either raw text or an audio file, runs scam analysis via Amazon Bedrock, and returns a score with an explanation.

---

## Table of contents

1. [Quick start](#1-quick-start)
2. [Architecture](#2-architecture)
3. [API reference](#3-api-reference)
4. [Lambda handler walkthrough](#4-lambda-handler-walkthrough)
5. [AWS services used](#5-aws-services-used)
6. [RequestLogger](#6-requestlogger)
7. [Configuration](#7-configuration)
8. [Deployment](#8-deployment)
9. [Local testing](#9-local-testing)
10. [Log files](#10-log-files)
11. [Error handling](#11-error-handling)

---

## 1. Quick start

```bash
cd backend

# Deploy to AWS (requires AWS CLI + SAM CLI)
sam build
sam deploy --guided          # first time — creates samconfig.toml
# Copy the ApiUrl output into frontend/.env as VITE_API_URL

# Re-deploy after code changes
sam build && sam deploy
```

Prerequisites:
- `aws configure` completed with an IAM user that has Admin or PowerUser access
- Amazon Bedrock model access granted for **Claude 3 Haiku** in `ap-southeast-1` (see [Configuration](#7-configuration))

---

## 2. Architecture

```
Browser / Mobile App
        │
        │  POST /analyze  (JSON)
        ▼
 AWS API Gateway  (prod stage)
        │
        ▼
 AWS Lambda  handler.py
        │
        ├─── audio present? ──────────────────────────────────────────────┐
        │                                                                 │
        │  NO (text-only, live call)         YES (uploaded file)         │
        │                                                                 │
        │  skip S3 + Transcribe              ┌─► Amazon S3               │
        │                                   │   (temporary audio store)  │
        │                                   │                            │
        │                                   └─► Amazon Transcribe        │
        │                                       (audio → text)           │
        │                                                                 │
        └──────────────────────────────── full transcript ◄──────────────┘
                                                 │
                                                 ▼
                                        Amazon Bedrock
                                     (Claude 3 Haiku via
                                      Bedrock InvokeModel)
                                                 │
                                          score + explanation
                                                 │
                                                 ▼
                                   Response JSON to browser
                                   Log .txt saved to S3
```

### Key design decisions

| Decision | Reason |
|----------|--------|
| Text-only path skips Transcribe | Real-time calls use Web Speech API in the browser; Lambda only needs to run Bedrock (~1-2 s) |
| Audio path still uses Transcribe | File uploads have no real-time requirement; Transcribe is accurate for multiple languages |
| Context sent with every request | Bedrock sees the full conversation each time, not just the latest chunk |
| Scores returned to browser | Accumulation and alert logic runs client-side, avoiding state in Lambda |
| Logs saved to S3 | Lambda is stateless; S3 provides durable per-request logs at `logs/YYYY/MM/DD/` |

---

## 3. API reference

### `POST /analyze`

**Content-Type:** `application/json`

#### Request body

All fields are optional depending on mode.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `transcript` | `string` | No | Full conversation transcript accumulated so far. Sent alone for live calls; sent alongside `audio` for file uploads to provide context. |
| `audio` | `string` | No | Base64-encoded audio file. Omit for text-only (live call) mode. |
| `mimeType` | `string` | No | MIME type of the audio (`audio/mp4`, `audio/webm`, `audio/wav`, etc.). Required if `audio` is present. |

**Text-only example** (live call, ~1-2 s round-trip):
```json
{
  "transcript": "Hello I am calling from Bank Negara Malaysia. Your account has been flagged."
}
```

**Audio upload example** (~15-30 s round-trip):
```json
{
  "audio":      "AAAAFGZ0eXBNNFYgAAACAGZyZWUAAAA...",
  "mimeType":   "audio/mp4",
  "transcript": "Previously recognised text here..."
}
```

#### Response body

HTTP 200:

| Field | Type | Description |
|-------|------|-------------|
| `score` | `number` | Scam likelihood, 0 (clean) to 100 (definite scam) |
| `explanation` | `string` | ≤ 80-word summary of detected indicators |
| `newText` | `string` | Transcription of the uploaded audio (empty for text-only calls) |
| `logKey` | `string` | S3 key of the saved log file, e.g. `logs/2026/04/26/1745678901-a3f2bc.txt` |
| `backendLog` | `string[]` | All log lines from this request (replayed in the browser console) |

HTTP 500:
```json
{ "error": "Internal server error" }
```

#### CORS

All responses include:
```
Access-Control-Allow-Origin: *
Access-Control-Allow-Headers: Content-Type
Access-Control-Allow-Methods: POST,OPTIONS
```

`OPTIONS` preflight requests return HTTP 200 immediately.

---

## 4. Lambda handler walkthrough

`src/handler.py` — entry point is `handler(event, context)`.

```
1. OPTIONS check → return 200 immediately (CORS preflight)

2. Parse request body
   - audio_b64  = body.get('audio', '')
   - mime_type  = body.get('mimeType', 'audio/webm')
   - transcript = body.get('transcript', '')

3. Create RequestLogger (timestamps every step)

4. If audio_b64 is present:
   a. base64-decode → raw bytes
   b. Detect audio format from MIME type
   c. PUT to S3:  audio/{uuid}.{ext}
   d. Start Transcribe job pointing at S3 URI
   e. Poll every 2 s (up to 25 s) until COMPLETED or FAILED
   f. Download transcript JSON from the result URI
   g. Extract text from results.transcripts[0].transcript

5. Build full_transcript = transcript + ' ' + new_text  (trimmed)

6. Call _analyze(full_transcript):
   a. If empty → return (0, 'Listening...')
   b. Build prompt with Malaysian scam pattern context
   c. bedrock.invoke_model(modelId, body)
   d. Parse JSON from response: { score, explanation }
   e. Clamp score to 0-100

7. logger.save_to_s3()   →  logs/YYYY/MM/DD/{ts}-{uuid}.txt

8. Return { newText, score, explanation, logKey, backendLog }
```

### Audio format detection

```python
fmt_map = {
    'audio/webm': 'webm',
    'audio/ogg':  'ogg',
    'audio/mp4':  'mp4',
    'audio/wav':  'wav',
    'audio/mpeg': 'mp3',
}
base_mime = mime_type.split(';')[0].strip()
audio_format = fmt_map.get(base_mime, 'webm')
```

The `MediaFormat` parameter passed to Transcribe must match the actual file format. Mismatch causes the job to fail.

### Bedrock prompt design

The prompt instructs Claude to return **only** a JSON object:
```
{"score": <integer 0-100>, "explanation": "<under 80 words>"}
```

Malaysian-specific scam patterns are listed explicitly in the prompt:
- Impersonation of PDRM, Bank Negara, LHDN, MCMC, Pos Malaysia
- Requests for urgent money transfer or gift cards
- Threats of arrest or account freezing
- Lottery / prize claim requiring upfront payment
- Requests for OTP or banking credentials
- "Macau scam" tactics

`temperature: 0` is used to make the response deterministic.

---

## 5. AWS services used

### Amazon S3 (`the-kopicoders-2026-test-1`)

Two key prefixes:

| Prefix | Contents | Lifecycle |
|--------|----------|-----------|
| `audio/` | Uploaded audio files (base64-decoded) | Deleted after 1 day (lifecycle rule) |
| `logs/YYYY/MM/DD/` | Per-request `.txt` log files | No expiry (kept for audit) |

### Amazon Transcribe

- Service: `transcribe` in `ap-southeast-1`
- Job names: `scam-{uuid_hex}` (unique per request)
- Polling interval: 2 seconds
- Max wait: 25 seconds (API Gateway hard limit is 29 s)
- If job exceeds 25 s: returns empty string, Bedrock still runs on existing transcript

### Amazon Bedrock

- Service: `bedrock-runtime` in `ap-southeast-1`
- Model: `anthropic.claude-3-haiku-20240307-v1:0`
- Max tokens: 256 (sufficient for a JSON score + 80-word explanation)
- Temperature: 0

**Important:** Bedrock model access must be manually granted in the AWS Console before the first deployment. See [Configuration](#7-configuration).

---

## 6. RequestLogger

`RequestLogger` is a lightweight per-request logger defined inside `handler.py`. It has no external dependencies.

### How it works

```python
logger = RequestLogger()
logger.log('S3', 'Upload complete | key: audio/abc.mp4 | size: 45,231 bytes | duration: 0.23s')
logger.log('Transcribe', 'Poll #2 | status: COMPLETED | elapsed: 4.2s')
logger.log('Bedrock', 'Response received | duration: 1.1s | score: 72')
log_key = logger.save_to_s3()
```

Each line is formatted as:
```
[  4.20s] [Transcribe] Poll #2 | status: COMPLETED | elapsed: 4.2s
```

Where the first number is seconds elapsed since the request started.

### Methods

| Method | Description |
|--------|-------------|
| `log(service, message)` | Appends a line and prints to CloudWatch |
| `entries()` | Returns list of all lines (sent in API response as `backendLog`) |
| `_full_text()` | Builds the complete file content with header |
| `save_to_s3()` | Writes the full text to S3, returns the S3 key |
| `save_locally(filename)` | Writes to `/tmp/{filename}` — used during local testing |

### Service tags used in log lines

| Tag | Logged when |
|-----|-------------|
| `[Handler]` | Request received, input summary, completion |
| `[S3]` | Audio file upload |
| `[Transcribe]` | Job start, each poll, completion/failure |
| `[Bedrock]` | Model invocation, response parsing |
| `[Logger]` | Log file saved to S3 |

---

## 7. Configuration

All configuration is hardcoded in `src/handler.py` (top of file):

```python
BUCKET_NAME     = "the-kopicoders-2026-test-1"
BEDROCK_REGION  = "ap-southeast-1"
BEDROCK_MODEL_ID = "anthropic.claude-3-haiku-20240307-v1:0"
TRANSCRIBE_LANG = "en-US"
```

To change the transcription language:

| Language | Code |
|----------|------|
| English (US) | `en-US` |
| Bahasa Malaysia | `ms-MY` |
| Mandarin (Simplified) | `zh-CN` |

### Granting Bedrock model access (one-time)

1. Sign in to the AWS Console
2. Switch region to `ap-southeast-1`
3. Navigate to **Amazon Bedrock → Model access**
4. Click **Modify model access**
5. Check **Anthropic → Claude 3 Haiku**
6. Click **Save changes** — status becomes *Access granted* within ~1 minute

Without this step, Lambda returns HTTP 500 with an `AccessDeniedException`.

---

## 8. Deployment

The project uses **AWS SAM** (Serverless Application Model).

### First deployment

```bash
cd backend
sam build
sam deploy --guided
```

SAM will prompt for:
- **Stack name:** `perisai-backend`
- **AWS Region:** `ap-southeast-1`
- **Confirm changeset:** yes

After deployment, SAM prints:

```
Outputs
-------
ApiUrl: https://abc123xyz.execute-api.ap-southeast-1.amazonaws.com/prod/analyze
```

Copy this URL into `frontend/.env`:
```
VITE_API_URL=https://abc123xyz.execute-api.ap-southeast-1.amazonaws.com/prod/analyze
```

### Re-deploying after code changes

```bash
sam build && sam deploy
```

### What SAM creates

| Resource | Type | Notes |
|----------|------|-------|
| `AudioBucket` | S3 Bucket | Lifecycle: delete audio after 1 day |
| `AnalyzeFunction` | Lambda Function | 60 s timeout, Python 3.11 |
| `ScamApi` | API Gateway REST API | Single POST /analyze endpoint |
| IAM Role | Lambda execution role | S3 CRUD, Transcribe, Bedrock permissions |

---

## 9. Local testing

The handler can be invoked directly without deploying to AWS. The `save_locally()` method is used instead of `save_to_s3()` when testing (the handler currently has `save_locally` enabled — swap back to `save_to_s3()` before deploying).

### Text-only analysis (no audio)

```bash
cd backend/src
S3_BUCKET=the-kopicoders-2026-test-1 python3 - <<'EOF'
import handler, json

event = {
    'httpMethod': 'POST',
    'body': json.dumps({
        'transcript': 'Hello, I am calling from Bank Negara Malaysia. Your account has been compromised.'
    })
}
result = handler.handler(event, None)
print(result['statusCode'])
print(json.loads(result['body']))
EOF
```

### Audio file upload test

```bash
cd backend/src
python3 - <<'EOF'
import handler, json, base64

with open('/path/to/test.m4a', 'rb') as f:
    audio_b64 = base64.b64encode(f.read()).decode()

event = {
    'httpMethod': 'POST',
    'body': json.dumps({
        'audio':      audio_b64,
        'mimeType':   'audio/mp4',
        'transcript': ''
    })
}
result = handler.handler(event, None)
print(json.loads(result['body']))
EOF
```

---

## 10. Log files

Each request creates a `.txt` file in S3 at:
```
logs/{YYYY}/{MM}/{DD}/{unix_timestamp}-{8_char_uuid}.txt
```

Example: `logs/2026/04/26/1745678901-a3f2bc.txt`

### File format

```
Scam Guard — Request Log
Timestamp : 2026-04-26 10:30:01 UTC
Services  : Amazon S3  |  Amazon Transcribe  |  Amazon Bedrock
============================================================
[  0.00s] [Handler] Request received | method: POST
[  0.01s] [Handler] Input | has_audio: True | mimeType: audio/mp4 | transcript_len: 0 chars
[  0.01s] [S3] Upload complete | bucket: the-kopicoders-2026-test-1 | key: audio/uuid.mp4 | size: 45,231 bytes | duration: 0.23s
[  0.24s] [Transcribe] Job started | name: scam-abc123 | lang: en-US | format: mp4
[  2.25s] [Transcribe] Poll #1 | status: IN_PROGRESS | elapsed: 2.0s
[  4.26s] [Transcribe] Poll #2 | status: COMPLETED | elapsed: 4.0s | transcript: "Hello I am calling from..."
[  4.27s] [Bedrock] Invoking model | id: anthropic.claude-3-haiku-20240307-v1:0 | region: ap-southeast-1 | transcript_len: 72 chars
[  5.38s] [Bedrock] Response received | duration: 1.11s | raw: {"score": 78, "explanation": "Caller impersonates..."}
[  5.38s] [Bedrock] Parsed | score: 78 | explanation: "Caller impersonates Bank Negara..."
[  5.38s] [Handler] Complete | score: 78
[  5.40s] [Logger] Log saved → s3://the-kopicoders-2026-test-1/logs/2026/04/26/1745678901-a3f2bc.txt
```

### Viewing logs

**AWS Console:**
S3 → `the-kopicoders-2026-test-1` → `logs/` → navigate by date → download file

**AWS CLI:**
```bash
# List today's logs
aws s3 ls s3://the-kopicoders-2026-test-1/logs/2026/04/26/

# Download a specific log
aws s3 cp s3://the-kopicoders-2026-test-1/logs/2026/04/26/1745678901-a3f2bc.txt .

# View CloudWatch logs (real-time)
aws logs tail /aws/lambda/perisai-backend-AnalyzeFunction --follow
```

---

## 11. Error handling

| Situation | Behaviour |
|-----------|-----------|
| Transcribe job FAILED | `new_text = ''`; Bedrock still runs on existing transcript; failure reason logged |
| Transcribe polling timeout (>25 s) | Same as FAILED — returns empty string |
| Bedrock returns malformed JSON | Returns `(0, 'Analysis unavailable.')`; raw response logged |
| `audio_b64` is empty | Skips S3 + Transcribe; Bedrock analyses `transcript` directly |
| `transcript` is empty | Returns `(0, 'Listening...')` without calling Bedrock |
| Any unhandled exception | HTTP 500 `{"error": "Internal server error"}`; full traceback in CloudWatch |
| Log upload to S3 fails | Prints error to CloudWatch; does not fail the main request |
