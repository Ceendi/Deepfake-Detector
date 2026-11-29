import argparse
import json
import os
import sys
import uuid

import boto3
import numpy as np
import pika
import soundfile as sf
from botocore.client import Config

s3_key = os.environ.get("S3_ADMIN_KEY", "minioadmin")
s3_secret = os.environ.get("S3_ADMIN_SECRET", "minioadmin")
rabbit_user = os.environ.get("RABBITMQ_USER", "deepfake")
rabbit_pass = os.environ.get("RABBITMQ_PASSWORD", "changeme_dev")
parser = argparse.ArgumentParser()
parser.add_argument("file", nargs="?", default="test_audio.wav")
parser.add_argument(
    "--mode",
    choices=["fast", "accurate"],
    default="accurate",
    help="Wybierz tryb analizy: fast (tylko LCNN) lub accurate (ensemble WavLM-Base+ + LCNN)",
)
args = parser.parse_args()
local_file = args.file
mode = args.mode
is_custom = local_file != "test_audio.wav"
if is_custom:
    print(f"1. Używam własnego pliku audio: {local_file}")
    print(f"   Tryb analizy: {mode.upper()}")
    if not os.path.exists(local_file):
        print(f"BŁĄD: Plik {local_file} nie istnieje!")
        sys.exit(1)
else:
    print("1. Generowanie 3-sekundowego testowego pliku audio (fala sinusoidalna)...")
    print(f"   Tryb analizy: {mode.upper()}")
    sample_rate = 16000
    duration = 3
    t = np.linspace(0, duration, int(sample_rate * duration), False)
    audio_data = 0.5 * np.sin(2 * np.pi * 440 * t)
    local_file = "test_audio.wav"
    sf.write(local_file, audio_data, sample_rate)
print("2. Łączenie z systemem plików S3 (SeaweedFS) pod adresem localhost:8333...")
s3 = boto3.client(
    "s3",
    endpoint_url="http://localhost:8333",
    aws_access_key_id=s3_key,
    aws_secret_access_key=s3_secret,
    region_name="us-east-1",
    config=Config(s3={"addressing_style": "path"}),
)
analysis_id = str(uuid.uuid4())
bucket_name = "deepfake-uploads"
file_key = f"{analysis_id}.wav"
try:
    s3.upload_file(local_file, bucket_name, file_key)
    print(f" -> Pomyślnie wgrano fałszywe nagranie jako {file_key} do wiadra {bucket_name}")
except Exception as e:  # noqa: BLE001
    print(
        f" -> BŁĄD S3: Nie udało się wgrać pliku. Upewnij się, że odpalasz skrypt przez 'infisical run' i dockery działają. Szegóły: {e}"
    )
print("3. Łączenie z kolejką RabbitMQ na localhost:5672...")
try:
    creds = pika.PlainCredentials(rabbit_user, rabbit_pass)
    conn = pika.BlockingConnection(
        pika.ConnectionParameters(host="localhost", port=5672, credentials=creds)
    )
    ch = conn.channel()
    payload = {
        "analysis_id": analysis_id,
        "correlation_id": f"corr-test-{analysis_id}",
        "file_bucket": bucket_name,
        "file_key": file_key,
        "mode": mode,
    }
    ch.basic_publish(
        exchange="analysis.exchange",
        routing_key="analysis.audio",
        body=json.dumps(payload).encode(),
        properties=pika.BasicProperties(content_type="application/json", delivery_mode=2),
    )
    print(f" -> Pomyślnie wysłano zlecenie analizy: {json.dumps(payload)}")
    print("\n4. Nasłuchuję na eventy od analizatora (progress i results)...")
    q_res = ch.queue_declare(queue="", exclusive=True)
    tmp_queue = q_res.method.queue
    ch.queue_bind(exchange="analysis.exchange", queue=tmp_queue, routing_key="analysis.progress")
    ch.queue_bind(exchange="analysis.exchange", queue=tmp_queue, routing_key="analysis.results")

    def callback(ch, method, properties, body):
        msg = json.loads(body)
        if msg.get("analysis_id") == analysis_id:
            print(f"\n[RECEIVED {method.routing_key.upper()}]:")
            print(json.dumps(msg, indent=2, ensure_ascii=False))
            if method.routing_key == "analysis.results":
                print("\nAnaliza zakończona. Zamykam mock test.")
                ch.stop_consuming()

    ch.basic_consume(queue=tmp_queue, on_message_callback=callback, auto_ack=True)
    ch.start_consuming()
    conn.close()
except Exception as e:  # noqa: BLE001
    print(f" -> BŁĄD RabbitMQ: {e}")
if not is_custom and os.path.exists(local_file):
    os.remove(local_file)
