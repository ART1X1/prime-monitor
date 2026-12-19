"""Запуск отдельного процесса из JupyterLab и остановка кнопкой ■."""
import os
import subprocess
import sys
from getpass import getpass
from pathlib import Path


def launch(settings):
    project = Path(__file__).resolve().parents[2]
    candidates = [
        project / ".venv/bin/python",
        project / ".venv/Scripts/python.exe",
        project.parent.parent / ".venv/bin/python",
        Path(sys.executable),
    ]
    python = next(p for p in candidates if p.is_file())
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRIME_")}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(project / "src"), env.get("PYTHONPATH")]))
    env["PYTHONIOENCODING"] = "utf-8"
    env["PRIME_NOTEBOOK"] = "1"
    for key, value in settings.items():
        if str(value).strip():
            env["PRIME_" + key] = str(value).strip()

    print("Папка проекта", project, flush=True)
    cmd = [str(python), "-B", "-u", "-m", "prime.bot_local"]
    process = subprocess.Popen(cmd, cwd=project, env=env, text=True, encoding="utf-8",
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    prompts = {
        "PRIME_INPUT_TOKEN": "Вставь новый токен BotFather. Ввод скрыт. ",
        "PRIME_INPUT_DSN": "Вставь строку подключения из /db. Ввод скрыт. ",
    }
    try:
        for line in process.stdout:
            if line.strip() in prompts:
                process.stdin.write(getpass(prompts[line.strip()]).strip() + "\n")
                process.stdin.flush()
            else:
                print(line, end="", flush=True)
        if process.wait() != 0:
            raise RuntimeError("Запуск прерван. Проверь сообщение выше и повтори вторую ячейку.")
    except KeyboardInterrupt:
        print("Останавливаю бот…", flush=True)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stdin.close()
        process.stdout.close()
    if settings["MODE"] != "preview":
        print("Бот остановлен. Сохранённые отчёты остались в папке data.")
