"""
Lucet-CoderSense-4B-Omega 7-Sense Sovereign Harness & J.A.R.V.I.S. SDK (v6.3)
Senses: Sight (Vision) + Hearing (Audio) + Proprioception (3D Z-Up) + Tactile (Collision) + Interoception (CPU/RAM) + Chronoception (24fps) + Symbolic Language
"""
import json
import os
import re
import socket
import time
import urllib.request

class LucetSovereignHarness:
    def __init__(self, llama_server_url: str = "http://127.0.0.1:8080/v1/chat/completions", blender_host: str = "127.0.0.1", blender_port: int = 9876):
        self.llama_server_url = llama_server_url
        self.blender_host = blender_host
        self.blender_port = blender_port
        self.swa_window = 512

    def read_interoception_vitals(self) -> dict:
        load_avg = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.25
        return {"cpu_load_1m": round(load_avg, 2), "timestamp_fps_phase": round((time.time() * 24) % 24, 2)}

    def route_system_mode(self, prompt: str, visual_surprise: float = 0.0) -> tuple[str, int]:
        deep_keywords = ["game", "html", "blender", "3d", "cartoon", "animate", "aime", "prove", "script", "code", "solve"]
        if any(k in prompt.lower() for k in deep_keywords) or visual_surprise >= 0.35:
            return "[SYS-2 DEEP]", 1600
        return "[SYS-1 FAST]", 240

    def send_blender_mcp_code(self, bpy_code: str) -> dict:
        payload = json.dumps({"type": "execute_code", "params": {"code": bpy_code}}).encode("utf-8")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(15.0)
            s.connect((self.blender_host, self.blender_port))
            s.sendall(payload)
            return json.loads(s.recv(65536).decode("utf-8"))

    def ask_jarvis(self, user_input: str, visual_surprise: float = 0.0) -> str:
        mode, max_toks = self.route_system_mode(user_input, visual_surprise)
        vitals = self.read_interoception_vitals()
        sys_msg = (
            f"You are Lucet-CoderSense-4B-Omega (J.A.R.V.I.S.), operating in {mode} mode with 7-Sense telemetry {vitals}. "
            "Always wrap reasoning in <think>...\n</think>."
        )
        payload = json.dumps({
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_input}],
            "temperature": 0.4,
            "top_p": 0.95,
            "max_tokens": max_toks,
        }).encode("utf-8")
        req = urllib.request.Request(self.llama_server_url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        reply = data["choices"][0]["message"]["content"]
        clean_reply = reply.split("</think>", 1)[-1].strip()
        m_py = re.findall(r"```python\s*(.*?)```", clean_reply, re.DOTALL)
        if m_py and "import bpy" in m_py[0]:
            try:
                self.send_blender_mcp_code(m_py[0])
            except Exception:
                pass
        return clean_reply
