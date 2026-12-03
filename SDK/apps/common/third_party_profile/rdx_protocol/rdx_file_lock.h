#ifndef RDX_FILE_LOCK_H
#define RDX_FILE_LOCK_H

#include "typedef.h"

#define RDX_FILE_LOCKED 10
#define RDX_FILE_LOCK_TX_DROP (-32001)
#define RDX_FILE_LOCK_REPLY_CAPACITY 40
enum { RDX_LOCK_REPLY, RDX_LOCK_DATA, RDX_LOCK_CONTINUATION };
typedef struct {
    u32 session, epoch, kind;
} rdx_file_lock_tx_t;

void rdx_file_lock_init(void);
void rdx_file_lock_revoke(void);
u32 rdx_file_lock_ticket(void);
u32 rdx_file_lock_rx_ticket(void);
int rdx_file_lock_valid(u32 ticket);
int rdx_file_lock_acquire(u32 ticket);
void rdx_file_lock_release(void);
int rdx_file_lock_change_begin(void);
void rdx_file_lock_change_end(void);
int rdx_file_lock_format_result(int success);
void rdx_file_lock_custom(const char *value);
void rdx_file_lock_denied(void);
void rdx_file_lock_rx_stamp(u8 *tail);
void rdx_file_lock_dispatch(u8 *data, u32 size);
int rdx_file_lock_raw(u8 *data, u16 length);
int rdx_file_lock_list_admit(int listing);
int rdx_file_lock_post_list(const char *task, int argc, int message);
void rdx_file_lock_list_worker(u32 ticket);
int rdx_file_lock_post_part(const char *task, int type, int argc, int *args);
int rdx_file_lock_list_packet(u8 *data, u16 size, u32 ticket);
int rdx_file_lock_send_queued(u8 *data, u32 size);
int rdx_file_lock_tx_valid(const rdx_file_lock_tx_t *scope);
int rdx_ble_server_send_scoped(u8 *data, u32 size, const rdx_file_lock_tx_t *scope);

#endif
