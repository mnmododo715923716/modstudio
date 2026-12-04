"""Code shared by the web control program and the in-container runner.

Everything here only *reads* untrusted archives/files with explicit limits; nothing
loads or executes JAR contents.
"""
