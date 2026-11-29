"""FamilyFilm.exe entry point (PyInstaller one-file) - also runs from source:
.venv/Scripts/pythonw.exe FamilyFilm.pyw [movie]"""
import sys

from familyfilter.desktop import main

if __name__ == "__main__":
    sys.exit(main())
