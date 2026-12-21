#include <stdio.h>
#include "shared.h"

typedef void (*cmd_fn)(void);

static void cmd_start(void)
{
    g_running = 1;
}

static void cmd_stop(void)
{
    g_running = 0;
}

static void cmd_status(void)
{
    printf("frames=%d\n", g_frame_count);
}

static cmd_fn g_cmd_table[] = { cmd_start, cmd_stop, cmd_status };

void dispatch_command(int idx)
{
    if (idx < 0 || idx >= 3) {
        printf("unknown command %d\n", idx);
        return;
    }
    g_cmd_table[idx]();                           /* (4) function-pointer dispatch */
}
