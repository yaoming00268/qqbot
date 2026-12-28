# Three Python executable roles embed precompiled modules and share the DLL tree;
# Desktop GUI is delivered as the standalone native Rust binary qqbot_studio.exe.
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata, collect_submodules

root = Path(SPECPATH).parent
repo_root = root.parent


def _root_asset(name: str) -> str:
    candidate = repo_root / name
    return str(candidate if candidate.exists() else (root / name))


source_modules = [path.stem for path in root.glob("*.py")
                  if not path.name.startswith(("test_", "submit_"))
                  and path.stem not in {"conftest", "testing_sandbox", "renpy_bridge_agent", "singing_worker", "voicestudio_bridge", "voice_training_worker"}]
resources = [(str(root / "console_tools/README.md"), "console_tools"),
             (str(root / "vtuber_web"), "vtuber_web"),
             (str(root / "console_tools/MAIN.md"), "console_tools"),
             (str(root / "console_tools/API.md"), "console_tools"),
             (str(root / "skills/web-protocol"), "skills/web-protocol"),
             (str(root / "skills/bilibili-creator"), "skills/bilibili-creator"),
             (str(root / "skills/group-slang"), "skills/group-slang"),
             (str(root / "renpy_bridge_agent.py"), "."), (str(root / "vm_guest"), "vm_guest"),
             (_root_asset("config.yaml.example"), "."),
             (_root_asset("GEMINI_WEB_WORKER_README.md"), "."),
             (_root_asset("QQBOT_V6_0_RELEASE_NOTES.md"), "."),
             (_root_asset("VOICE_README.md"), "."),
             (_root_asset("VOICE_TRAINING_README.md"), "."),
             (_root_asset("SINGING_README.md"), "."),
             (_root_asset("BROADCAST_README.md"), "."),
             (_root_asset("VTUBER_README.md"), "."),
             (str(root / "requirements-broadcast.txt"), "."),
             (str(root / "singing_worker.py"), "."),
             (str(root / "singing"), "singing"),
             (str(root / "third_party/VoiceStudio-NOTICE.md"), "third_party"),
             (str(root / "third_party/VoiceStudio-LICENSE.txt"), "third_party"),
             (_root_asset("tools/voice-engine/requirements-inference.txt"), "voice")]
resources += [(str(root / name), "voice_runtime") for name in (
    "voicestudio_bridge.py", "voice_config.py", "voice_emotions.py", "voice_text.py", "voice_stream.py",
    "voice_model_cache.py", "audio_processing.py", "singing_config.py", "voice_training_config.py")]
resources += [(str(root / name), "training_runtime") for name in ("voice_training_worker.py", "voice_training_download.py")]
resources += collect_data_files("rapidocr_onnxruntime")
resources += copy_metadata("curl-cffi")
resources += collect_data_files("pykakasi")
resources += collect_data_files("deepseek_harness_runtime")
resources += collect_data_files("bilibili_api")
resources += collect_data_files("curl_cffi")
resources += copy_metadata("bilibili-api-python")
for distribution in ("pykakasi", "silk-python", "deepseek-harness-sdk", "deepseek-harness-runtime-bin"):
    resources += copy_metadata(distribution)

a = Analysis([str(root / "build_support/entry.py")], pathex=[str(root)],
    binaries=collect_dynamic_libs("uiautomation") + collect_dynamic_libs("curl_cffi"), datas=resources,
    hiddenimports=source_modules + ["console_tools.server", "console_tools.cli", "console_tools.rpc_server", "playwright.sync_api"]
        + collect_submodules("web_gemini_agent") + collect_submodules("agent_core") + collect_submodules("plugins") + collect_submodules("providers") + collect_submodules("prompting") + collect_submodules("pysilk.backends.cython")
        + collect_submodules("pycaw") + collect_submodules("comtypes")
        + collect_submodules("bilibili_api")
        + collect_submodules("curl_cffi")
        + collect_submodules("deepseek_harness") + collect_submodules("deepseek_harness_runtime"),
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=["torch", "torchvision", "tensorflow", "pandas", "scipy", "sympy", "matplotlib", "sklearn",
              "IPython", "notebook", "jupyter", "pytest", "tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6", "webview",
              "matplotlib_inline", "debugpy", "ipykernel", "ipywidgets", "jupyter_client", "jupyter_core",
              "traitlets", "jedi", "parso", "eventlet", "gevent", "paramiko"],
    noarchive=False, optimize=0)
pyz = PYZ(a.pure)
programs = [EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, debug=False,
                bootloader_ignore_signals=False, strip=False, upx=False, console=console,
                contents_directory="_internal")
            for name, console in (("QQBot", True),
                                  ("QQBotCLI", True), ("QQBotMCP", True))]
suite = COLLECT(*programs, a.binaries, a.datas, strip=False, upx=False, name="QQBot")
