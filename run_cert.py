"""Run the backend locally against Housing Bank's CERTIFICATION environment.

Loads .env, then .env.certification on top (certification wins), and starts uvicorn
on port 10000, so the Bruno "Local" environment works unchanged. No auto-reload: the reload
child process would lose the DNS fallback below, so restart after editing code.
Use the VS Code debug config "FastAPI: HBTF certification", or: .venv/Scripts/python run_cert.py

Local development only - Render keeps reading its own environment variables.
"""
import os
import socket

import uvicorn
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)  # certificate and key paths in the env files are relative
load_dotenv(".env.certification", override=True)
load_dotenv(".env")  # everything certification doesn't set (Firebase, other banks)

if "certification" not in os.getenv("HBTF_API_BASE", ""):
    raise SystemExit("HBTF_API_BASE in .env.certification doesn't point at certification - stopping")

# Some ISPs' DNS can't resolve *.openbanking.hbtf.com. Fall back to the address public DNS
# gives, only when the normal lookup fails; TLS still verifies the real hostname.
_real_getaddrinfo = socket.getaddrinfo


def _getaddrinfo(host, *args, **kwargs):
    try:
        return _real_getaddrinfo(host, *args, **kwargs)
    except socket.gaierror:
        if isinstance(host, str) and host.endswith("openbanking.hbtf.com"):
            return _real_getaddrinfo("141.0.0.218", *args, **kwargs)
        raise


socket.getaddrinfo = _getaddrinfo

if __name__ == "__main__":
    print(f"HBTF certification: {os.getenv('HBTF_API_BASE')} | timeout {os.getenv('HBTF_TIMEOUT', '25')} s")
    uvicorn.run("main:app", host="0.0.0.0", port=10000)
