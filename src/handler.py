import json
import boto3
import base64
import time
import uuid
import os
import urllib.request
from datetime import datetime, timezone

BUCKET_NAME = "the-kopicoders-2026-test-1"
BEDROCK_REGION = "ap-southeast-1"
BEDROCK_MODEL_ID = "anthropic.claude-3-haiku-20240307-v1:0"
TRANSCRIBE_LANG = "en-US"

s3_client = boto3.client('s3')
transcribe_client = boto3.client('transcribe', region_name=BEDROCK_REGION)
bedrock_client = boto3.client('bedrock-runtime', region_name=BEDROCK_REGION)


class RequestLogger:
    """Builds a timestamped log, streams to CloudWatch, and saves a .txt to S3."""

    def __init__(self):
        self._lines = []
        self._start = time.time()
        self._timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')

    def log(self, service, message):
        elapsed = time.time() - self._start
        line = f'[{elapsed:6.2f}s] [{service}] {message}'
        self._lines.append(line)
        print(line)  # also goes to CloudWatch Logs

    def entries(self):
        """Compact list of all lines — returned to the frontend as backendLog."""
        return list(self._lines)

    def _full_text(self):
        header = (
            f'Scam Call Detector — Request Log\n'
            f'Timestamp : {self._timestamp}\n'
            f'Services  : Amazon S3  |  Amazon Transcribe  |  Amazon Bedrock\n'
            f'{"=" * 60}\n'
        )
        return header + '\n'.join(self._lines) + '\n'

    def save_to_s3(self):
        now = datetime.now(timezone.utc)
        key = f'logs/{now.strftime("%Y/%m/%d")}/{int(time.time())}-{uuid.uuid4().hex[:8]}.txt'
        try:
            s3_client.put_object(
                Bucket=BUCKET_NAME,
                Key=key,
                Body=self._full_text().encode('utf-8'),
                ContentType='text/plain',
            )
            self.log('Logger', f'Log saved → s3://{BUCKET_NAME}/{key}')
        except Exception as e:
            print(f'Log upload failed: {e}')
        return key

    def save_locally(self, filename):
        """For local testing — saves the log to a file instead of S3."""
        now = datetime.now(timezone.utc)
        key = f'logs/{now.strftime("%Y/%m/%d")}/{int(time.time())}-{uuid.uuid4().hex[:8]}.txt'
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(self._full_text())
            self.log('Logger', f'Log saved locally → {filename}')
        except Exception as e:
            print(f'Local log save failed: {e}')
        return key


def handler(event, context):
    if event.get('httpMethod') == 'OPTIONS':
        return _response(200, {})

    logger = RequestLogger()
    logger.log('Handler', f'Request received | method: {event.get("httpMethod")}')

    try:
        body = json.loads(event.get('body') or '{}')
        audio_b64 = body.get('audio', '')
        mime_type = body.get('mimeType', 'audio/webm')
        previous_transcript = body.get('transcript', '')

        logger.log('Handler', (
            f'Input | has_audio: {bool(audio_b64)} | '
            f'mimeType: {mime_type} | '
            f'transcript_len: {len(previous_transcript)} chars'
        ))

        new_text = ''
        if audio_b64:
            new_text = _transcribe_audio(audio_b64, mime_type, logger)

        full_transcript = (previous_transcript + ' ' + new_text).strip() if new_text else previous_transcript
        score, explanation = _analyze(full_transcript, logger)

        logger.log('Handler', f'Complete | score: {score}')
        # log_key = logger.save_to_s3()
        log_key = logger.save_locally(f'local-log-{int(time.time())}.txt')  # for local testing

        return _response(200, {
            'newText': new_text,
            'score': score,
            'explanation': explanation,
            'logKey': log_key,
            'backendLog': logger.entries(),
        })

    except Exception as e:
        logger.log('Handler', f'ERROR: {e}')
        # logger.save_to_s3()
        logger.save_locally(f'local-log-{int(time.time())}.txt')  # for local testing
        return _response(500, {'error': 'Internal server error'})


def _transcribe_audio(audio_b64, mime_type, logger):
    audio_data = base64.b64decode(audio_b64)
    audio_size = len(audio_data)

    fmt_map = {
        'audio/webm': 'webm',
        'audio/ogg': 'ogg',
        'audio/mp4': 'mp4',
        'audio/wav': 'wav',
        'audio/mpeg': 'mp3',
    }
    base_mime = mime_type.split(';')[0].strip()
    audio_format = fmt_map.get(base_mime, 'webm')

    audio_key = f'audio/{uuid.uuid4()}.{audio_format}'

    t0 = time.time()
    s3_client.put_object(Bucket=BUCKET_NAME, Key=audio_key, Body=audio_data)
    # logger.log('S3', (
    #     f'Upload complete | bucket: {BUCKET_NAME} | key: {audio_key} | '
    #     f'size: {audio_size:,} bytes | duration: {time.time() - t0:.2f}s'
    # ))

    job_name = f'scam-{uuid.uuid4().hex}'
    t0 = time.time()
    transcribe_client.start_transcription_job(
        TranscriptionJobName=job_name,
        Media={'MediaFileUri': f's3://{BUCKET_NAME}/{audio_key}'},
        MediaFormat=audio_format,
        LanguageCode=TRANSCRIBE_LANG,
    )
    logger.log('Transcribe', (
        f'Job started | name: {job_name} | lang: {TRANSCRIBE_LANG} | format: {audio_format}'
    ))

    # Poll up to 25 s to stay under API Gateway's 29 s limit
    poll = 0
    deadline = time.time() + 25
    while time.time() < deadline:
        poll += 1
        resp = transcribe_client.get_transcription_job(TranscriptionJobName=job_name)
        status = resp['TranscriptionJob']['TranscriptionJobStatus']
        logger.log('Transcribe', f'Poll #{poll} | status: {status} | elapsed: {time.time() - t0:.1f}s')

        if status == 'COMPLETED':
            uri = resp['TranscriptionJob']['Transcript']['TranscriptFileUri']
            with urllib.request.urlopen(uri) as r:
                data = json.loads(r.read())
            transcript = data['results']['transcripts'][0]['transcript']
            logger.log('Transcribe', (
                f'COMPLETED | total_time: {time.time() - t0:.2f}s | '
                f'transcript: "{transcript[:120]}{"…" if len(transcript) > 120 else ""}"'
            ))
            return transcript

        if status == 'FAILED':
            reason = resp['TranscriptionJob'].get('FailureReason', 'unknown')
            logger.log('Transcribe', f'FAILED | reason: {reason}')
            return ''

        time.sleep(2)

    logger.log('Transcribe', 'TIMEOUT after 25 s — returning empty')
    return ''


def _analyze(transcript, logger):
    if not transcript.strip():
        logger.log('Bedrock', 'Skipped — transcript is empty')
        return 0, 'Listening...'

    prompt = f"""You are a scam call detection AI helping users in Malaysia. Analyze this phone call transcript.

Common Malaysian scam patterns to detect:
- Impersonation of PDRM, Bank Negara, LHDN, MCMC, or Pos Malaysia
- Requests to transfer money urgently or buy gift cards / prepaid cards
- Threats of arrest, account freezing, or legal action
- Claims of prizes or lottery winnings needing upfront payment
- Requests for banking credentials or OTP codes
- "Macau scam" or "phone scam" tactics

Transcript:
{transcript}

Reply with ONLY a JSON object and nothing else:
{{"score": <integer 0-100>, "explanation": "<under 80 words>"}}"""

    logger.log('Bedrock', (
        f'Invoking model | id: {BEDROCK_MODEL_ID} | '
        f'region: {BEDROCK_REGION} | transcript_len: {len(transcript)} chars'
    ))
    t0 = time.time()

    resp = bedrock_client.invoke_model(
        modelId=BEDROCK_MODEL_ID,
        body=json.dumps({
            'anthropic_version': 'bedrock-2023-05-31',
            'messages': [{'role': 'user', 'content': prompt}],
            'max_tokens': 256,
            'temperature': 0,
        }),
    )

    result = json.loads(resp['body'].read())
    raw = result['content'][0]['text'].strip()
    logger.log('Bedrock', f'Response received | duration: {time.time() - t0:.2f}s | raw: {raw[:200]}')

    try:
        parsed = json.loads(raw)
        score = max(0, min(100, int(parsed['score'])))
        explanation = parsed.get('explanation', '')
        logger.log('Bedrock', f'Parsed | score: {score} | explanation: "{explanation[:80]}"')
        return score, explanation
    except (json.JSONDecodeError, KeyError, ValueError) as e:
        logger.log('Bedrock', f'Parse error: {e}')
        return 0, 'Analysis unavailable.'


def _response(status, body):
    return {
        'statusCode': status,
        'headers': {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Allow-Methods': 'POST,OPTIONS',
            'Content-Type': 'application/json',
        },
        'body': json.dumps(body),
    }
