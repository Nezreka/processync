"""song analysis, mirrored from SoulSync (see PROVENANCE.md in this folder).

features.analyze measures one song; isolated runs it in a child process
over a line protocol so a crash, a hang or a yield costs one song, never
the worker.
"""
