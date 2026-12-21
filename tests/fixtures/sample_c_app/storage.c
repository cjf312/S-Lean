#include <stdio.h>
#include "shared.h"

int save_frame(const char *path, const unsigned char *data, int len)
{
    FILE *fp = fopen(path, "wb");
    if (fp == NULL) {
        return -1;
    }
    if (len > FRAME_BYTES) {
        return -2;                                /* (2) fp is never closed on this path */
    }
    if (fwrite(data, 1, (size_t)len, fp) != (size_t)len) {
        fclose(fp);
        return -3;
    }
    fclose(fp);
    return 0;
}
