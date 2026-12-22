import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_menu_entry_install_and_remove(tmp_path):
    env = {**os.environ, "XDG_DATA_HOME": str(tmp_path)}
    entry = tmp_path / "applications/campaign-vault.desktop"
    subprocess.run([ROOT / "install-launcher.sh"], env=env, check=True)
    assert f'Exec="{ROOT}/campaign-tools"' in entry.read_text()
    subprocess.run([ROOT / "install-launcher.sh", "--remove"], env=env, check=True)
    assert not entry.exists()
