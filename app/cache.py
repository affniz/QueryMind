import logging

import redis

from .config import settings

logger = logging.getLogger(__name__)

cache = redis.Redis.from_url(settings.REDIS_URL)


def purge_query_cache(user_id: int, dataset_id: int) -> None:
    """Drop cached answers that may include rows from a dataset.

    That is every dataset-scoped answer for the dataset, plus all of the user's
    folder-scoped answers (any of which may have joined against it).
    """
    patterns = (f"query:{int(user_id)}:{int(dataset_id)}:*", f"folder_query:{int(user_id)}:*")
    try:
        for pattern in patterns:
            keys = list(cache.scan_iter(match=pattern, count=500))
            for start in range(0, len(keys), 500):
                cache.delete(*keys[start:start + 500])
    except redis.RedisError as e:
        logger.warning("Could not purge cached answers for dataset %s: %s", dataset_id, e)
