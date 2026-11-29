## What's new in v1.19

**Dewey now builds for macOS and Linux as well as Windows**
- Downloads for the other systems are attached to this release automatically a few minutes after it is published: Dewey-macOS-arm64.zip (Apple Silicon Macs) and Dewey-linux-x86_64.tar.gz. Each comes with a .sha256 checksum
- On a Mac, right-click Dewey.app and choose Open the first time, because the app is not signed with an Apple developer certificate. On Linux, extract the archive and run ./Dewey (it needs Tk, for example `sudo apt install python3-tk` is only needed when running from source)
- Intel Macs can run Dewey from source. Drag and drop of folders is still Windows-only for now

**What changed to make that work**
- Opening a file, showing it in the folder, and moving files to the trash now use each system's own tools (Finder and the Trash on a Mac, xdg-open and gio on Linux)
- The mouse wheel works on every system, including smooth trackpad scrolling, and Linux wheel buttons
- On a Mac, Cmd works as well as Ctrl for the shortcuts and for selecting several images, right-click works with Ctrl-click, and the delete key deletes
- Dialogs on Linux no longer fail to become modal, and the viewer and compare buttons look the same on every system
- Where your data lives: on Windows (and when running from source) nothing changes. The packaged Mac and Linux apps keep the library in your user data folder (`~/Library/Application Support/Dewey` or `~/.local/share/dewey`). Put a file called portable.txt next to the program to keep everything beside it instead
- The window icon is set on every system
- New self-test: run `Dewey --smoke` (or `python image_library.py --smoke`) to open the main window and every kind of window on a throwaway library. It prints SMOKE OK, or says which window failed. The automatic builds run it on each system

Existing libraries work as they are.
