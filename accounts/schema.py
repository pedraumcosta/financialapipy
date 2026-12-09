def without_trailing_slashes(result, generator, request, public):
    """
    The router accepts every path with or without a trailing slash. The
    description shows one form, the one without.
    """
    result['paths'] = {path.rstrip('/'): item for path, item in result['paths'].items()}
    return result
