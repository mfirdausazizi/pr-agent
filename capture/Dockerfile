FROM python:3.14.10-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
WORKDIR /app
COPY uv.lock ./
RUN python - <<'PY'
import subprocess, sys, tomllib
names = {"uvicorn", "click", "h11", "pyjwt", "cryptography", "cffi", "pycparser"}
packages = {p["name"]: p for p in tomllib.load(open("uv.lock", "rb"))["package"] if p["name"] in names}
assert packages.keys() == names
with open("requirements.txt", "w") as output:
    for name, package in packages.items():
        hashes = ["--hash=" + w["hash"] for w in package["wheels"]]
        print(f"{name}=={package['version']}", *hashes, file=output)
subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", "--only-binary=:all:",
                "--require-hashes", "-r", "requirements.txt"], check=True)
PY
RUN mkdir -m 0700 /data && chown 10001:10001 /data
COPY capture/receiver.py capture/snapshot.py ./capture/
USER 10001:10001
EXPOSE 3000
CMD ["python", "-B", "-m", "capture.receiver"]
