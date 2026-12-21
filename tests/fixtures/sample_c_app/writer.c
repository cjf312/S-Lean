#include <stdio.h>
#include "shared.h"

void *writer_thread(void *arg)
{
    int n = 0;
    (void)arg;
    while (g_running && n < MAX_FRAMES) {
        pthread_mutex_lock(&g_file_lock);         /* (1) lock order: file -> buf */
        pthread_mutex_lock(&g_buf_lock);
        save_frame("frame.bin", g_frame_buffer, FRAME_BUF_SIZE);
        pthread_mutex_unlock(&g_buf_lock);
        pthread_mutex_unlock(&g_file_lock);
        n++;
    }
    return NULL;
}
