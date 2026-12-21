#ifndef SHARED_H
#define SHARED_H

#include <pthread.h>
#include "config.h"

extern pthread_mutex_t g_buf_lock;
extern pthread_mutex_t g_file_lock;
extern volatile int g_running;
extern int g_frame_count;
extern unsigned char g_frame_buffer[FRAME_BUF_SIZE];

void init_buffers(void);
void *acquisition_thread(void *arg);
void *writer_thread(void *arg);
int save_frame(const char *path, const unsigned char *data, int len);
void dispatch_command(int idx);

#endif
