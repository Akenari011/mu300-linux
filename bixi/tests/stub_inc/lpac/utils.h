#pragma once
#include <stdlib.h>

static inline void set_deprecated_env_name(const char *cur, const char *old)
{
    (void)cur;
    (void)old;
}

static inline int getenv_or_default(const char *name, int defval)
{
    const char *v = getenv(name);
    return (v && *v) ? atoi(v) : defval;
}
