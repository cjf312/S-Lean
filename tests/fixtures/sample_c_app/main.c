/*
 * Frame grabber demo (S-Lean test fixture with planted bugs)
 *   (1) acquisition_thread locks buf->file, writer_thread locks file->buf  : AB-BA deadlock
 *   (2) save_frame leaks the FILE* on the "frame too large" path           : fopen leak
 *   (3) g_frame_count is incremented by a worker and read by main unlocked : data race
 *   (4) dispatch_command calls through a function-pointer table            : blind spot
 */
#include <stdio.h>
#include <stdlib.h>
#include "shared.h"

pthread_mutex_t g_buf_lock = PTHREAD_MUTEX_INITIALIZER;
pthread_mutex_t g_file_lock = PTHREAD_MUTEX_INITIALIZER;
volatile int g_running = 0;
int g_frame_count = 0;

int main(int argc, char **argv)
{
    pthread_t acq, writer;
    int cmd = 0;

    init_buffers();
    g_running = 1;
    if (pthread_create(&acq, NULL, acquisition_thread, NULL) != 0) {
        fprintf(stderr, "cannot start acquisition thread\n");
        return 1;
    }
    if (pthread_create(&writer, NULL, writer_thread, NULL) != 0) {
        fprintf(stderr, "cannot start writer thread\n");
        return 1;
    }
    if (argc > 1) {
        cmd = atoi(argv[1]);
    }
    dispatch_command(cmd);
    printf("frames captured: %d\n", g_frame_count);   /* (3) unlocked read */
    g_running = 0;
    pthread_join(acq, NULL);
    pthread_join(writer, NULL);
    return 0;
}
