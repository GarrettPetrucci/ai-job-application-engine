"""Change token for bounded dashboard read projections."""


def file_stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def workspace_stamp(engine, owner):
    workspace, database = engine.workspace, engine.db.path
    wal = file_stamp(database.with_name(database.name + '-wal'))
    if wal and not wal[1]:
        wal = None  # Opening the database to read leaves an empty log behind; it holds no change.
    return (file_stamp(database), wal) + tuple(file_stamp(path) for path in (
        workspace.path('config.json'), workspace.path('review_answers.json'), workspace.path('posting_reviews.json'), workspace.path('posting_rechecks', owner)))
