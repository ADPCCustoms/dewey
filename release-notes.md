## What's new in v1.20

**Fixes the Linux build**
- The Linux download from v1.19 started but could not draw thumbnails: on that build Pillow's Tk hook is missing ("invalid command name PyImagingPhoto"), so the first image grid failed. Dewey now falls back to Tk's own image reader whenever Pillow's hook is unavailable, on any system. Where Pillow's hook works (Windows, macOS) nothing changes
- The window icon is now read by Tk directly instead of through Pillow

**Build checks**
- The automatic builds save the self-test output and show SMOKE OK, or a warning, in the run summary and in `gh run view`
- The workflow uses newer versions of the GitHub actions it relies on (checkout 6, setup-python 6, upload-artifact 7), which removes the Node.js 20 deprecation warning

macOS and Linux downloads are attached automatically a few minutes after this release is published. Existing libraries work as they are.
