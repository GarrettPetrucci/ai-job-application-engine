"""Change token for bounded dashboard read projections."""


def file_stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def workspace_stamp(engine, owner):
    workspace, database = engine.workspace, engine.db.path
    return tuple(file_stamp(path) for path in (
        database, database.with_name(database.name + '-wal'), workspace.path('config.json'),
        workspace.path('posting_reviews.json'), workspace.path('posting_rechecks', owner)))
