#include "app_config.h"
#include "system/includes.h"
#include "syscfg_id.h"
#include "user_cfg.h"
#include "rdx_file_lock.h"
#include "rdx_ble_session.h"
#include "rdx_ble_server.h"
#include "rdx_protocol.h"
#include "rdx_adv_policy.h"
#include "rdx_file_download.h"
#include "rdx_util.h"

extern int sha256Compute(const void *data, int length, u8 *digest);
typedef struct {
    u32 areas[6];
    u16 offsets[256];
    u32 bookkeeping[8];
} lock_vm_directory_t;

extern int vm_status(lock_vm_directory_t *snapshot);
extern u8 vm_init_check(void);
extern void rdx_protocol_recieve_data_handle(u8 *data, u16 length);
extern void rdx_app_custom_command_parse(char *cmd, char *value);
extern void rdx_file_lock_list_info(u32 ticket);
extern void rdx_file_lock_list_part(int pack, int result, u32 ticket);
extern void rdx_protocol_lock_list_cancel(void);

enum { LOCK_UNKNOWN, LOCK_OPEN, LOCK_SET };
typedef struct {
    u32 magic;
    u8 state, version, reserved[2], salt[16], digest[32];
    u32 checksum;
} lock_record_t;

typedef struct {
    u32 session, ticket;
} lock_stamp_t;

typedef struct {
    u32 magic, session, epoch, protected;
} lock_packet_t;

static lock_record_t saved;
static u32 epoch = 1, session = 1, users;
static u32 frame_session;
static u32 list_ticket, list_ops;
static u8 list_posted, list_cleaning;
static u8 state, changing, checking, initialized, check_tx, marker_present;
static rdx_ble_async_token_t owner;
static u8 granted;
static lock_stamp_t rx;
static u8 rx_lease;
static char *checked_value;
static void list_cleanup_schedule(void);

static void advance(u32 *serial)
{
    if (++*serial >= 0xffffffffu) *serial = 1;
}

static int live(const rdx_ble_async_token_t *token)
{
    rdx_ble_link_state_t *link = rdx_ble_session_rdx_token_resolve(token, 1);
    return link && link->rdx_ccc_configured;
}

static u32 current(void)
{
    return !changing && (state == LOCK_OPEN ||
           (state == LOCK_SET && granted && live(&owner))) ? epoch : 0;
}

u32 rdx_file_lock_ticket(void)
{
    local_irq_disable();
    u32 ticket = state == LOCK_OPEN && !changing ? 0xffffffffu : current();
    local_irq_enable();
    return ticket;
}

int rdx_file_lock_valid(u32 ticket)
{
    local_irq_disable();
    int ok = ticket && (ticket == current() ||
             (ticket == 0xffffffffu && state == LOCK_OPEN && !changing));
    local_irq_enable();
    return ok;
}

int rdx_file_lock_acquire(u32 ticket)
{
    local_irq_disable();
    int ok = rdx_file_lock_valid(ticket);
    if (ok) ++users;
    local_irq_enable();
    return ok;
}

void rdx_file_lock_release(void)
{
    local_irq_disable();
    if (users) --users;
    local_irq_enable();
}

void rdx_file_lock_revoke(void)
{
    local_irq_disable();
    granted = 0;
    advance(&epoch);
    advance(&session);
    local_irq_enable();
    rdx_file_download_lock_changed();
    list_cleanup_schedule();
}

static u32 checksum(lock_record_t *record)
{
    return rdx_util_crc32((u8 *)record, sizeof(*record) - sizeof(record->checksum), NULL);
}

void rdx_file_lock_init(void)
{
    if (initialized) return;
    lock_vm_directory_t *directory = malloc(sizeof(*directory));
    u32 marker = 0;
    if (directory && vm_init_check() && !vm_status(directory)) {
        marker_present = directory->offsets[VM_RDX_FILE_LOCK_MARK] &&
                         vm_read(VM_RDX_FILE_LOCK_MARK, &marker, sizeof(marker)) == sizeof(marker) &&
                         marker == 0x314d4c46;
        if (!directory->offsets[VM_RDX_FILE_LOCK_MARK] && !directory->offsets[VM_RDX_FILE_LOCK]) {
            state = LOCK_OPEN;
        } else if (marker_present && directory->offsets[VM_RDX_FILE_LOCK] &&
                   vm_read(VM_RDX_FILE_LOCK, &saved, sizeof(saved)) == sizeof(saved) &&
                   saved.magic == 0x314b4c46 && saved.version == 1 &&
                   (saved.state == LOCK_OPEN || saved.state == LOCK_SET) &&
                   saved.checksum == checksum(&saved)) {
            state = saved.state;
        }
    }
    free(directory);
    initialized = 1;
}

static int store(lock_record_t *record)
{
    lock_record_t verified;
    u32 marker = 0x314d4c46, readback = 0;
    if (!marker_present)
        marker_present = vm_write(VM_RDX_FILE_LOCK_MARK, &marker, sizeof(marker)) == sizeof(marker) &&
                         vm_read(VM_RDX_FILE_LOCK_MARK, &readback, sizeof(readback)) == sizeof(readback) &&
                         marker == readback;
    record->magic = 0x314b4c46;
    record->version = 1;
    record->checksum = checksum(record);
    int ok = marker_present && vm_write(VM_RDX_FILE_LOCK, record, sizeof(*record)) == sizeof(*record) &&
             vm_read(VM_RDX_FILE_LOCK, &verified, sizeof(verified)) == sizeof(verified) &&
             !memcmp(record, &verified, sizeof(verified));
    local_irq_disable();
    if (ok) saved = *record;
    state = ok ? record->state : LOCK_UNKNOWN;
    granted = 0;
    advance(&epoch);
    local_irq_enable();
    return ok ? 0 : -1;
}

int rdx_file_lock_change_begin(void)
{
    local_irq_disable();
    int busy = changing || checking || users || list_posted || list_cleaning || rdx_file_download_generation() ||
               rdx_is_file_transfer_active() || rdx_uxfile_is_datFileInfo_loading();
    if (!busy && check_tx) {
        BLE_SendData *sender = rdx_protocol_get_ble_send_data();
        busy = sender && (sender->send_pending || sender->sendQueue.size);
        if (!busy) check_tx = 0;
    }
    if (!busy) {
        changing = 1;
        list_ticket = 0;
    }
    local_irq_enable();
    return busy ? -1 : 0;
}

void rdx_file_lock_change_end(void)
{
    local_irq_disable();
    changing = 0;
    local_irq_enable();
    list_cleanup_schedule();
}

int rdx_file_lock_format_result(int success)
{
    lock_record_t empty = {0};
    empty.state = LOCK_OPEN;
    if (!success || !changing) return 0;
    return state == LOCK_OPEN || !store(&empty);
}

static int packet(const u8 *data, u16 length, u32 stamp, u32 access, int protected)
{
    if (!length || length > 65535 - sizeof(lock_packet_t)) return 0;
    lock_packet_t *message = malloc(sizeof(*message) + length);
    if (!message) return 0;
    *message = (lock_packet_t){0x014b4c46, stamp, access, protected};
    memcpy(message + 1, data, length);
    u16 size = sizeof(*message) + length;
    if (protected) check_tx = 1;
    int result = rdx_protocol_packet_send(message, size);
    free(message);
    return result == size ? length : 0;
}

int rdx_file_lock_send_queued(u8 *data, u32 size)
{
    lock_packet_t header;
    if (size <= sizeof(header)) return rdx_ble_server_send(data, size);
    memcpy(&header, data, sizeof(header));
    if (header.magic != 0x014b4c46) return rdx_ble_server_send(data, size);
    rdx_file_lock_tx_t scope = {header.session, header.epoch, header.protected ? RDX_LOCK_DATA : RDX_LOCK_REPLY};
    int result = rdx_ble_server_send_scoped(data + sizeof(header), size - sizeof(header), &scope);
#if TCFG_RDX_APP_RX_TRACE_ENABLE
    if (scope.kind == RDX_LOCK_REPLY && result == RDX_FILE_LOCK_TX_DROP) {
        printf("[RDX_FILELOCK_TX] stage=drop reason=stale session=%u epoch=%u\n",
               scope.session, scope.epoch);
    }
#endif
    return result == RDX_FILE_LOCK_TX_DROP ? 0 : result;
}

int rdx_file_lock_tx_valid(const rdx_file_lock_tx_t *scope)
{
    local_irq_disable();
    int ok = scope->session == session && (scope->kind == RDX_LOCK_CONTINUATION ||
             (scope->epoch == epoch && (scope->kind == RDX_LOCK_REPLY || scope->epoch == current())));
    local_irq_enable();
    return ok;
}

static void reply(const char *result)
{
    rdx_ble_async_token_t token;
    rdx_ble_link_state_t *link = NULL;
    if (rx.session && rx.session == session && rdx_ble_session_rdx_token_capture(&token, 1)) {
        link = rdx_ble_session_rdx_token_resolve(&token, 1);
    }
    if (!link || !link->rdx_ccc_configured || link->mtu_size < 20) {
#if TCFG_RDX_APP_RX_TRACE_ENABLE
        printf("[RDX_FILELOCK_TX] stage=skip reason=%s session=%u result=%s\n",
               !link ? "session" : (!link->rdx_ccc_configured ? "ccc" : "mtu"), rx.session, result);
#endif
        return;
    }
    char text[RDX_FILE_LOCK_REPLY_CAPACITY];
    u16 size = snprintf(text, sizeof(text), "*DEV#custom#filelock#%s#", result);
    u16 mtu = link->mtu_size;
    u32 stamp = rx.session, access = epoch;
    u16 queued = 0;
    while (queued < size) {
        u16 count = MIN(size - queued, mtu);
        if (!packet((u8 *)text + queued, count, stamp, access, 0)) break;
        queued += count;
    }
#if TCFG_RDX_APP_RX_TRACE_ENABLE
    printf("[RDX_FILELOCK_TX] stage=queue session=%u epoch=%u bytes=%u/%u ASCII: %s\n",
           stamp, access, queued, size, text);
#endif
}

void rdx_file_lock_denied(void)
{
    reply("locked");
}

static int digest_ok(const u8 *salt, const char *code, u8 *out)
{
    u8 input[26];
    memcpy(input, salt, 16);
    memcpy(input + 16, code, 10);
    return sha256Compute(input, sizeof(input), out) == 1;
}

void rdx_file_lock_custom(const char *value)
{
    rdx_ble_async_token_t token;
    if (!rx.session || rx.session != session ||
        !rdx_ble_session_rdx_token_capture(&token, 1) || !live(&token)) return;
    if (!value || value != checked_value) { reply("bad_arg"); return; }
    local_irq_disable();
    int first = state == LOCK_OPEN;
    int busy = changing || checking || (first && rdx_file_lock_change_begin());
    if (!busy) checking = 1;
    local_irq_enable();
    if (busy) { reply("busy"); return; }
    const char *result = "io";
    lock_record_t record = saved;
    u8 hash[32];
    if (first) {
        memset(&record, 0, sizeof(record));
        record.state = LOCK_SET;
        get_random_number(record.salt, sizeof(record.salt));
        if (digest_ok(record.salt, value, record.digest) && rx.session == session &&
            live(&token) && !store(&record)) result = "ok";
    } else if (state == LOCK_SET && digest_ok(record.salt, value, hash)) {
        u8 difference = 0;
        for (unsigned index = 0; index < sizeof(hash); ++index) difference |= hash[index] ^ record.digest[index];
        result = difference ? "bad_code" : "ok";
    }
    local_irq_disable();
    if (rx.session == session && live(&token)) {
        if (!strcmp(result, "ok")) {
            owner = token;
            granted = 1;
        } else {
            granted = 0;
            advance(&epoch);
        }
    }
    checking = changing = 0;
    local_irq_enable();
    if (strcmp(result, "ok")) rdx_file_download_lock_changed();
    list_cleanup_schedule();
    reply(result);
}

void rdx_file_lock_rx_stamp(u8 *tail)
{
    rdx_ble_async_token_t token;
    local_irq_disable();
    lock_stamp_t stamp = {session, current()};
    if (!rdx_ble_session_rdx_token_capture(&token, 1) || !live(&token)) stamp.session = 0;
    local_irq_enable();
    *tail++ = 0;
    memcpy(tail, &stamp, sizeof(stamp));
}

u32 rdx_file_lock_rx_ticket(void)
{
    return (state == LOCK_OPEN || (rx.session && rx.session == session)) &&
           rdx_file_lock_valid(rx.ticket) ? rx.ticket : 0;
}

void rdx_file_lock_dispatch(u8 *data, u32 size)
{
    if (!data || size <= sizeof(rx) + 1 || size > 65535 + sizeof(rx) + 1) return;
    u16 length = size - sizeof(rx) - 1;
    memcpy(&rx, data + length + 1, sizeof(rx));
    rdx_protocol_recieve_data_handle(data, length);
    if (rx_lease) {
        local_irq_disable();
        if (rx_lease == 2) --list_ops;
        rx_lease = 0;
        rdx_file_lock_release();
        local_irq_enable();
        list_cleanup_schedule();
    }
    memset(&rx, 0, sizeof(rx));
}

int rdx_file_lock_raw(u8 *data, u16 length)
{
    static const char prefix[] = "*APP#custom#filelock";
    if (length >= sizeof(prefix) - 1 && !memcmp(data, prefix, sizeof(prefix) - 1) &&
        (length == sizeof(prefix) - 1 || data[sizeof(prefix) - 1] == '#')) {
        char code[11] = {0};
        int valid = length == 32 && data[31] == '#';
        for (unsigned index = 0; valid && index < 10; ++index) {
            u8 byte = data[21 + index];
            valid = (byte >= 'A' && byte <= 'Z') || (byte >= 'a' && byte <= 'z') ||
                    (byte >= '0' && byte <= '9');
            code[index] = byte;
        }
        checked_value = valid ? code : NULL;
        rdx_app_custom_command_parse("filelock", code);
        checked_value = NULL;
        return 1;
    }
    return 0;
}

static void list_cleanup(u32 ticket)
{
    local_irq_disable();
    list_posted = 0;
    int discard = list_ticket == ticket && !list_ops && !rdx_file_lock_valid(ticket);
    if (discard) list_cleaning = 1;
    local_irq_enable();
    if (discard) {
        rdx_protocol_lock_list_cancel();
        local_irq_disable();
        list_ticket = list_cleaning = 0;
        local_irq_enable();
    }
}

static void list_cleanup_retry(void *unused)
{
    local_irq_disable();
    list_posted = 0;
    local_irq_enable();
    list_cleanup_schedule();
}

static void list_cleanup_schedule(void)
{
    local_irq_disable();
    u32 ticket = list_ticket;
    int post = ticket && !rdx_file_lock_valid(ticket) && !list_posted && !list_cleaning && !list_ops;
    if (post) list_posted = 1;
    local_irq_enable();
    if (!post) return;
    int msg[] = {(int)list_cleanup, 1, (int)ticket};
    if (os_taskq_post_type("app_core", Q_CALLBACK, 3, msg) &&
        !sys_timeout_add(NULL, list_cleanup_retry, 20)) list_posted = 0;
}

static int list_acquire(u32 ticket)
{
    local_irq_disable();
    int ok = !list_cleaning && (!list_ticket || list_ticket == ticket) && rdx_file_lock_acquire(ticket);
    if (ok) { ++list_ops; list_ticket = ticket; }
    local_irq_enable();
    return ok;
}

static void list_leave(void)
{
    local_irq_disable();
    --list_ops;
    rdx_file_lock_release();
    local_irq_enable();
    list_cleanup_schedule();
}

int rdx_file_lock_list_admit(int listing)
{
    u32 ticket = rdx_file_lock_rx_ticket();
    if (listing ? list_acquire(ticket) : rdx_file_lock_acquire(ticket)) {
        rx_lease = listing ? 2 : 1;
        return 1;
    }
    reply(ticket ? "busy" : "locked");
    list_cleanup_schedule();
    return 0;
}

int rdx_file_lock_post_list(const char *task, int argc, int message)
{
    u32 ticket = rdx_file_lock_rx_ticket();
    if (!list_acquire(ticket)) return -1;
    int result = rdx_adv_uxfile_post(task, 2, message, ticket);
    if (result) list_leave();
    return result;
}

void rdx_file_lock_list_worker(u32 ticket)
{
    if (rdx_file_lock_valid(ticket)) rdx_file_lock_list_info(ticket);
    list_leave();
}

static int run_part(int pack, int argc, int *argv)
{
    if (argc == 2 && argv) {
        u32 ticket = (u32)argv[1];
        if (rdx_file_lock_valid(ticket)) {
            rdx_file_lock_list_part(pack, argv[0], ticket);
        }
    }
    list_leave();
    return 0;
}

int rdx_file_lock_post_part(const char *task, int type, int argc, int *args)
{
    u32 ticket = rdx_file_lock_rx_ticket();
    if (!list_acquire(ticket)) return -1;
    int msg[] = {(int)run_part, 3, args[2], args[3], (int)ticket};
    int result = os_taskq_post_type(task, type, 5, msg);
    if (result) list_leave();
    return result;
}

int rdx_file_lock_list_packet(u8 *data, u16 size, u32 ticket)
{
    if (!rdx_file_lock_valid(ticket)) return 0;
    return packet(data, size, session, ticket, 1);
}

int rdx_file_lock_bulk_allowed(u32 ticket, u32 offset)
{
    if (!ticket) return 1;
    if (offset) return session == frame_session;
    local_irq_disable();
    int valid = ticket == current();
    if (valid) frame_session = session;
    local_irq_enable();
    return valid;
}

int rdx_file_lock_bulk_send(u8 *data, u32 length, u32 ticket, u32 offset)
{
    if (!ticket) return rdx_ble_server_send(data, length);
    rdx_file_lock_tx_t scope = {frame_session, ticket, offset ? RDX_LOCK_CONTINUATION : RDX_LOCK_DATA};
    return rdx_ble_server_send_scoped(data, length, &scope);
}
