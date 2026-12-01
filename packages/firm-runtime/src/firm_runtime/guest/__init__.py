"""Scripts the host copies into the role VM and runs there.

Each module is standard library only and never imports the host package; the
launchers and the LLM CLI load ``guest_support`` from their own directory.
"""
