"""Records of what happened during a run: events, pictures and clips.

Every workflow run gets an id and a folder outside the repository. Nothing
here can delay or stop a run: writing happens on threads of its own, and a
failure to record is logged and otherwise ignored.
"""
