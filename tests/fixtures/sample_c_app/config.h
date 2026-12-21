#ifndef CONFIG_H
#define CONFIG_H

/* numeric budgets (S-Lean budget checker) */
#define FRAME_BUF_SIZE 4096     /* shared frame buffer capacity */
#define FRAME_BYTES 8192        /* bytes produced per frame: larger than the buffer! */
#define MAX_FRAMES 100
#define WRITER_PERIOD_MS 20

#endif
