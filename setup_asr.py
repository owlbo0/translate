"""Download the public Apache-2.0 Mandarin model from the Vosk publisher."""
from pathlib import Path
import tempfile
import urllib.request
import zipfile

URL = 'https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip'
ROOT = Path(__file__).resolve().parent / 'models'


def main():
    target = ROOT / 'vosk-model-small-cn-0.22'
    if (target / 'am' / 'final.mdl').is_file():
        print('Model already installed:', target)
        return
    ROOT.mkdir(exist_ok=True)
    print('Downloading official Vosk Mandarin model (~42 MB)...', flush=True)
    with tempfile.TemporaryFile() as output:
        with urllib.request.urlopen(URL, timeout=30) as response:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
                if output.tell() > 100 * 1024 * 1024:
                    raise ValueError('Unexpected archive size')
        output.seek(0)
        with zipfile.ZipFile(output) as archive:
            if sum(info.file_size for info in archive.infolist()) > 300 * 1024 * 1024:
                raise ValueError('Unexpected extracted size')
            for name in archive.namelist():
                if not (ROOT / name).resolve().is_relative_to(target.resolve()):
                    raise ValueError('Unsafe archive path')
            archive.extractall(ROOT)
    print('Installed:', target)


if __name__ == '__main__':
    main()
