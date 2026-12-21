#include <stdlib.h>
#include <string.h>
#include "shared.h"

unsigned char g_frame_buffer[FRAME_BUF_SIZE];

void init_buffers(void)
{
    memset(g_frame_buffer, 0, sizeof(g_frame_buffer));
}

static void grab_frame(unsigned char *dst, int len)
{
    int i;
    for (i = 0; i < len; i++) {
        dst[i] = (unsigned char)(i & 0xff);
    }
}

void *acquisition_thread(void *arg)
{
    unsigned char *scratch = (unsigned char *)malloc(FRAME_BYTES);
    (void)arg;
    if (scratch == NULL) {
        return NULL;
    }
    while (g_running) {
        grab_frame(scratch, FRAME_BYTES);
        pthread_mutex_lock(&g_buf_lock);          /* lock order: buf -> file */
        pthread_mutex_lock(&g_file_lock);
        memcpy(g_frame_buffer, scratch, FRAME_BUF_SIZE);
        pthread_mutex_unlock(&g_file_lock);
        pthread_mutex_unlock(&g_buf_lock);
        g_frame_count++;                          /* (3) written without any lock */
    }
    free(scratch);
    return NULL;
}
