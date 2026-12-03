"""Exercise file-lock authorization, persistence across unbind and format-only clearing."""
import ctypes
import hashlib
import re
import subprocess
import tempfile
import zlib
from pathlib import Path

from llvmlite import binding as llvm
from host_c_test_lib import ROOT, function, run_c_checks

FOLDER = ROOT / 'SDK/apps/common/third_party_profile/rdx_protocol'
STUBS = r'''
typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef unsigned long long size_t;
#define NULL ((void*)0)
#define MIN(a,b) ((a)<(b)?(a):(b))
#define VM_RDX_FILE_LOCK 172
#define VM_RDX_FILE_LOCK_MARK 173
#define Q_CALLBACK 0x300000
#define TCFG_RDX_APP_RX_TRACE_ENABLE 1
#define CHECK(expr) do { if (!(expr)) return __LINE__; } while (0)
void *malloc(size_t); void free(void*);
void *memcpy(void*,const void*,size_t); void *memset(void*,int,size_t);
int memcmp(const void*,const void*,size_t); int strcmp(const char*,const char*);
size_t strlen(const char*); int snprintf(char*,size_t,const char*,...);
char *strstr(const char*,const char*);
int sscanf(const char*,const char*,...);
typedef struct { u32 generation; } rdx_ble_async_token_t;
typedef struct { int rdx_ccc_configured; u16 mtu_size; } rdx_ble_link_state_t;
typedef struct { int send_pending; struct { u32 size; } sendQueue; } BLE_SendData;
static rdx_ble_link_state_t link={1,32};
static char wire[40];
static char trace_lines[4][160];
static unsigned trace_count;
static int fail_queue_part;
#define printf(...) snprintf(trace_lines[trace_count++ % 4],sizeof(trace_lines[0]),__VA_ARGS__)
static u32 posted_list;
static int lists_sent, fail_write, fail_unbind, unbind_ack, lock_writes, format_requests;
static int callback_msg[6], callback_pending, part_calls;
void local_irq_disable(void) {}
void local_irq_enable(void) {}
int rdx_ble_session_rdx_token_capture(rdx_ble_async_token_t *token,int active) { token->generation=1; return 1; }
rdx_ble_link_state_t *rdx_ble_session_rdx_token_resolve(const rdx_ble_async_token_t *token,int active) {
    return token->generation==1 ? &link : NULL;
}
int rdx_file_download_generation(void) { return 0; }
int rdx_is_file_transfer_active(void) { return 0; }
void rdx_file_download_lock_changed(void) {}
int rdx_uxfile_is_datFileInfo_loading(void) { return 0; }
BLE_SendData *rdx_protocol_get_ble_send_data(void) { return NULL; }
int rdx_protocol_packet_send(void *data,u16 len);
int rdx_ble_server_send(u8 *data,u32 len) {
    if (len>=sizeof(wire)) return -1;
    memcpy(wire,data,len); wire[len]=0; return 0;
}
int rdx_adv_uxfile_post(const char *task,int argc,int message,u32 ticket) { posted_list=ticket; return 0; }
int os_taskq_post_type(const char *task,int type,int argc,int *args) {
    if (strcmp(task,"app_core") || type!=Q_CALLBACK || callback_pending ||
        (argc!=3 && argc!=5) || args[1]!=argc-2) return -1;
    callback_msg[0]=type; memcpy(callback_msg+1,args,argc*sizeof(int)); callback_pending=1;
    return 0;
}
int sdk_dispatch(int count,int *message,void **host_callback_slot);
int sys_timeout_add(void *ptr,void (*callback)(void*),int ms) { return 1; }
void rdx_protocol_lock_list_cancel(void) {}
void rdx_file_lock_list_info(u32 ticket) { ++lists_sent; }
int mock_vm(int id,void *data,u16 size,int write);
u8 vm_init_check(void) { return 1; }
int vm_read(int id,void *data,u16 size) { return mock_vm(id,data,size,0); }
int vm_write(int id,void *data,u16 size) { ++lock_writes; return fail_write ? -1 : mock_vm(id,data,size,1); }
void get_random_number(u8 *data,u8 size) { memset(data,0x35,size); }
u32 rdx_util_crc32(u8 *data,u32 size,u32 *previous);

#define true 1
#define false 0
#define LOCAL_NAME_LEN 32
#define CFG_BT_NAME 1
#define RDX_DEFAULT_SHUT_DOWN_TIME 0
static int unbounding;
static struct { u8 bound_state; } rdx_bound_info={1};
void rdx_protocol_choose_to_unbound_ack_indicate(int result,int bound) { unbind_ack=result; }
int rdx_vm_set_bound_status(int value,int source) { if (!fail_unbind) rdx_bound_info.bound_state=value; return fail_unbind; }
void rdx_vm_ble_pairing_state_reset(void) {}
int syscfg_read_string(int id,u8 *name,int size,int ver) { return 0; }
int syscfg_write(int id,u8 *name,int size) { return size; }
void rdx_ble_server_reset_local_name(void) {}
void sys_set_auto_off_time(int timeout) {}
void rdx_record_mic_gain_set_default(void) {}
void rdx_hogp_input_cancel(void) {}
void rdx_vm_choose_to_unbound_cb(u8 result) {}
void rdx_uxfile_sd_format(void (*done)(u8)) { ++format_requests; }
void os_time_dly(int ticks) {}
void rdx_cpu_reset(void) {}
'''

CASES = r'''
int vm_status(lock_vm_directory_t *directory) {
    memset(directory,0,sizeof(*directory));
    directory->offsets[VM_RDX_FILE_LOCK]=mock_vm(VM_RDX_FILE_LOCK,NULL,0,0);
    directory->offsets[VM_RDX_FILE_LOCK_MARK]=mock_vm(VM_RDX_FILE_LOCK_MARK,NULL,0,0);
    return 0;
}
int rdx_protocol_packet_send(void *data,u16 len) {
    if (fail_queue_part && !--fail_queue_part) return 0;
    return rdx_file_lock_send_queued(data,len) ? 0 : len;
}
int rdx_ble_server_send_scoped(u8 *data,u32 len,const rdx_file_lock_tx_t *scope) {
    if (!rdx_file_lock_tx_valid(scope)) return RDX_FILE_LOCK_TX_DROP;
    int ret=rdx_ble_server_send(data,len);
    rdx_ble_server_trace_file_lock_att(scope,0x50,data,len,ret);
    return ret;
}
void rdx_app_custom_command_parse(char *cmd,char *value) { rdx_file_lock_custom(value); }
void rdx_file_lock_list_part(int pack,int ack,u32 ticket) {
    char part[24];
    int size=snprintf(part,sizeof(part),"part:%d:%d",pack,ack);
    ++part_calls; rdx_file_lock_list_packet((u8*)part,size,ticket);
}
static int dispatch_callback(void) {
    int message[6]; void *handler;
    if (!callback_pending) return 0;
    memcpy(message,callback_msg,sizeof(message)); callback_pending=0;
    if (message[1]==(int)run_part && message[2]==3) handler=(void*)run_part;
    else if (message[1]==(int)list_cleanup && message[2]==1) handler=(void*)list_cleanup;
    else return 0;
    return sdk_dispatch(6,message,&handler);
}
void rdx_protocol_recieve_data_handle(u8 *data,u16 len) {
    if (rdx_file_lock_raw(data,len) || !rdx_file_lock_list_admit(1)) return;
    int ack, pack;
    if (sscanf((char*)data,"*APP#listreq#%d#%d#",&ack,&pack)==2) {
        int args[]={0,2,pack,ack};
        rdx_file_lock_post_part("app_core",Q_CALLBACK,4,args);
    } else {
        rdx_file_lock_post_list("UXFILE",1,233);
    }
}
#define CODE(value) "*APP#custom#filelock#" value "#"
#define ACK(result) "*DEV#custom#filelock#" result "#"
#define GOOD CODE("A7k3P9x2Qm")
static int exchange(const char *request,const char *expected) {
    u8 message[64]; u16 len=strlen(request);
    memcpy(message,request,len); rdx_file_lock_rx_stamp(message+len);
    wire[0]=0; rdx_file_lock_dispatch(message,len+9);
    return !strcmp(wire,expected);
}
static int delivers_part(const char *request,const char *expected) {
    return exchange(request,"") && dispatch_callback() && !strcmp(wire,expected) &&
           !callback_pending && !users && !list_ops;
}
int test_open_list_part(void) {
    rdx_file_lock_init(); CHECK(delivers_part("*APP#listreq#0#1#","part:1:0"));
    CHECK(!trace_count);
    return 0;
}
int test_reply_trace(void) {
    rdx_file_lock_init();
    CHECK(exchange("*APP#getlist#",ACK("locked")) && trace_count==2);
    CHECK(strstr(trace_lines[0],"stage=att") && strstr(trace_lines[0],"len=28 ret=0 ASCII: " ACK("locked") "\n"));
    CHECK(strstr(trace_lines[1],"stage=queue") && strstr(trace_lines[1],"bytes=28/28 ASCII: " ACK("locked") "\n"));
    trace_count=0; link.mtu_size=20;
    CHECK(exchange("*APP#getlist#","#locked#") && trace_count==3);
    CHECK(strstr(trace_lines[0],"len=20 ret=0 ASCII: *DEV#custom#filelock\n"));
    CHECK(strstr(trace_lines[1],"len=8 ret=0 ASCII: #locked#\n"));
    trace_count=0; fail_queue_part=2;
    CHECK(exchange("*APP#getlist#","*DEV#custom#filelock") && trace_count==2);
    CHECK(strstr(trace_lines[1],"bytes=20/28"));
    trace_count=0; link.mtu_size=19;
    CHECK(exchange("*APP#getlist#","") && trace_count==1 && strstr(trace_lines[0],"stage=skip reason=mtu"));
    trace_count=0;
    CHECK(packet((const u8*)ACK("locked"),28,session-1,epoch,0));
    CHECK(trace_count==1 && strstr(trace_lines[0],"stage=drop reason=stale"));
    rdx_file_lock_tx_t scope={session,epoch,RDX_LOCK_REPLY};
    rdx_ble_server_trace_file_lock_att(&scope,0x50,(const u8*)"#locked#unused",8,-7);
    CHECK(strstr(trace_lines[1],"len=8 ret=-7 ASCII: #locked#\n"));
    return 0;
}
int test_locked_list_parts(void) {
    rdx_file_lock_init();
    CHECK(exchange("*APP#listreq#0#1#",ACK("locked")) && !callback_pending);
    CHECK(exchange(GOOD,ACK("ok")));
    CHECK(delivers_part("*APP#listreq#0#1#","part:1:0"));
    CHECK(delivers_part("*APP#listreq#1#1#","part:1:1"));
    CHECK(exchange("*APP#listreq#0#2#","") && callback_pending);
    CHECK(exchange("*APP#listreq#1#2#","") && users==1 && list_ops==1);
    rdx_file_lock_revoke(); CHECK(exchange(GOOD,ACK("ok")));
    CHECK(dispatch_callback() && part_calls==2 && !strcmp(wire,ACK("ok")));
    CHECK(dispatch_callback() && !users && !list_ops);
    CHECK(delivers_part("*APP#listreq#0#2#","part:2:0"));
    return 0;
}
int test_session(void) {
    rdx_file_lock_init();
    u32 open=rdx_file_lock_ticket(); CHECK(rdx_file_lock_acquire(open));
    CHECK(exchange(GOOD,ACK("busy"))); rdx_file_lock_release();
    CHECK(exchange(CODE("short"),ACK("bad_arg")));
    CHECK(exchange(CODE("A7k3P9x2Q!"),ACK("bad_arg")));
    CHECK(exchange(GOOD,ACK("ok")) && !rdx_file_lock_valid(open));
    u32 first=rdx_file_lock_ticket();
    CHECK(first && exchange("*APP#getlist#","") && posted_list==first);
    rdx_file_lock_list_worker(posted_list); CHECK(lists_sent==1);
    posted_list=0; CHECK(exchange("*APP#getlist#","") && posted_list==first);
    CHECK(exchange(CODE("A7k3P9x2QM"),ACK("bad_code")) && !rdx_file_lock_ticket());
    CHECK(exchange("*APP#getlist#",ACK("locked")));
    fail_write=1;
    CHECK(exchange(GOOD,ACK("ok")) && !rdx_file_lock_valid(first));
    rdx_file_lock_list_worker(posted_list); CHECK(lists_sent==1);
    u8 delayed[sizeof(GOOD)+8]=GOOD;
    rdx_file_lock_rx_stamp(delayed+sizeof(GOOD)-1);
    rdx_file_lock_revoke(); rdx_file_lock_dispatch(delayed,sizeof(delayed));
    CHECK(!rdx_file_lock_ticket());
    return 0;
}
static int unbind(int user,int format) {
    unbind_ack=-1; rdx_vm_choose_to_unbound_handle(user,format); return unbind_ack;
}
int test_unauthorized_unbind(void) {
    rdx_file_lock_init(); CHECK(!rdx_file_lock_ticket());
    CHECK(unbind(0,0)==0 && !rdx_file_lock_ticket());
    CHECK(!lock_writes && !format_requests);
    return 0;
}
int test_authorized_unbind(void) {
    rdx_file_lock_init();
    CHECK(exchange(GOOD,ACK("ok"))); u32 ticket=rdx_file_lock_ticket();
    fail_unbind=1; CHECK(unbind(1,0)==1 && rdx_file_lock_valid(ticket));
    fail_unbind=0; CHECK(unbind(1,0)==0);
    CHECK(!lock_writes && !format_requests);
    CHECK(!rdx_file_lock_valid(ticket) && !rdx_file_lock_ticket());
    CHECK(exchange("*APP#getlist#",ACK("locked")));
    return 0;
}
int expect_locked(void) {
    rdx_file_lock_init(); CHECK(!rdx_file_lock_ticket());
    CHECK(exchange("*APP#getlist#",ACK("locked")));
    CHECK(exchange(CODE("A7k3P9x2QM"),ACK("bad_code")) && !rdx_file_lock_ticket());
    CHECK(exchange(GOOD,ACK("ok")) && rdx_file_lock_ticket());
    return 0;
}
static int finish_format(int erased) {
    if (rdx_file_lock_change_begin()) return -1;
    int result=rdx_file_lock_format_result(erased); rdx_file_lock_change_end(); return result;
}
int test_format_failure(void) {
    rdx_file_lock_init(); CHECK(!rdx_file_lock_ticket());
    CHECK(unbind(1,1)==0 && format_requests==1 && !rdx_file_lock_ticket());
    CHECK(!rdx_file_lock_format_result(1));
    CHECK(finish_format(0)==0 && !rdx_file_lock_ticket());
    CHECK(!lock_writes);
    fail_write=1; CHECK(finish_format(1)==0 && !rdx_file_lock_ticket());
    return 0;
}
int test_format_success(void) {
    rdx_file_lock_init(); CHECK(!rdx_file_lock_ticket());
    CHECK(finish_format(1)==1 && rdx_file_lock_ticket() && lock_writes==1);
    CHECK(finish_format(1)==1 && lock_writes==1);
    return 0;
}
int expect_open(void) { rdx_file_lock_init(); CHECK(rdx_file_lock_ticket()); return 0; }
int expect_first_hash_io(void) {
    rdx_file_lock_init(); CHECK(rdx_file_lock_ticket());
    CHECK(exchange(GOOD,ACK("io"))); return 0;
}
int expect_io(void) {
    rdx_file_lock_init(); CHECK(!rdx_file_lock_ticket());
    CHECK(exchange(GOOD,ACK("io")) && !rdx_file_lock_ticket()); return 0;
}
'''


def sdk_sha256_success():
    archive = ROOT / 'SDK/cpu/br28/liba/crypto_toolbox_Osize.a'
    bitcode = subprocess.check_output(
        ['C:/JL/pi32/bin/llvm-ar.exe', 'p', str(archive), 'sha256.c.o'], timeout=60)
    with llvm.parse_bitcode(bitcode) as module:
        returns = [next(inst.operands).get_constant_value()
                   for block in module.get_function('sha256Compute').blocks
                   for inst in block.instructions if inst.opcode == 'ret']
    assert returns == [1], f'Review BR28 sha256Compute return ABI: {returns}'
    return returns[0]


def sdk_taskq_dispatcher():
    """Execute JL's dispatcher, supplying the full native callback address outside the 32-bit message."""
    archive = ROOT / 'SDK/cpu/br28/liba/system.a'
    bitcode = subprocess.check_output(
        ['C:/JL/pi32/bin/llvm-ar.exe', 'p', str(archive), 'os_task.c.o'], timeout=60)
    ir = subprocess.run(['C:/JL/pi32/bin/opt.exe', '-strip-debug', '-S', '-o', '-', '-'],
                        input=bitcode, capture_output=True, check=True, timeout=60).stdout.decode()
    dispatcher = re.search(r'^define [^\n]*@OSTaskQCallBack\(.*?^}', ir, re.M | re.S)
    assert dispatcher, 'Missing BR28 OSTaskQCallBack'
    body = re.sub(r', ![\w.]+ !\d+| #\d+', '', dispatcher[0]).replace('internal fastcc ', '')
    body = body.replace('i32* %argv)', 'i32* %argv, i32* %host_slot)', 1)
    body, slots = re.subn(r'getelementptr inbounds i32, i32\* %argv, i32 1$',
                          'getelementptr i32, i32* %host_slot, i32 0', body, flags=re.M)
    assert slots == 3, 'Review callback pointer slots in BR28 OSTaskQCallBack'
    llvm.initialize_native_target()
    llvm.initialize_native_asmprinter()
    target = llvm.Target.from_default_triple().create_target_machine()
    module = llvm.parse_assembly('%struct.os_event = type opaque\n'
                                 'define i8 @OSSemPost(%struct.os_event* %sem) { ret i8 0 }\n' + body)
    module.triple = llvm.get_default_triple()
    module.data_layout = str(target.target_data)
    module.verify()
    engine = llvm.create_mcjit_compiler(module, target)
    engine.finalize_object()
    return engine


def main():
    disk = {}
    sha_success = sdk_sha256_success()
    sha_result = sha_success
    dispatcher = sdk_taskq_dispatcher()
    llvm.add_symbol('sdk_dispatch', dispatcher.get_function_address('OSTaskQCallBack'))

    @ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_ushort, ctypes.c_int)
    def vm(slot, data, size, write):
        if not data:
            return slot in disk
        if write:
            disk[slot] = ctypes.string_at(data, size)
        elif len(disk.get(slot, b'')) == size:
            ctypes.memmove(data, disk[slot], size)
        else:
            return -1
        return size

    @ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
    def sha(data, length, output):
        ctypes.memmove(output, hashlib.sha256(ctypes.string_at(data, length)).digest(), 32)
        return sha_result

    @ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p)
    def crc(data, length, previous):
        return zlib.crc32(ctypes.string_at(data, length))

    for name, callback in [('mock_vm', vm), ('sha256Compute', sha), ('rdx_util_crc32', crc),
                           ('snprintf', ctypes.CDLL('msvcrt')._snprintf)]:
        llvm.add_symbol(name, ctypes.cast(callback, ctypes.c_void_p).value)
    lock = '\n'.join((FOLDER / name).read_text(encoding='utf-8') for name in ('rdx_file_lock.h', 'rdx_file_lock.c'))
    server = (FOLDER / 'rdx_ble_server.c').read_text(encoding='utf-8')
    att_trace = function(server, 'rdx_ble_server_trace_file_lock_att')
    send = function(server, 'rdx_ble_server_send_internal')
    assert 'rdx_ble_server_trace_file_lock_att(scope, snapshot.con_handle, data, len, ret)' in send[
        send.index('ret = app_ble_att_send_data('):]
    unbind = function((FOLDER / 'rdx_vm.c').read_text(encoding='utf-8'), 'rdx_vm_choose_to_unbound_handle')
    with tempfile.TemporaryDirectory(prefix='rdx-file-lock-') as directory:
        path = Path(directory) / 'lock.c'
        path.write_text(STUBS + re.sub(r'^#include.*$', '', lock, flags=re.M) + att_trace + unbind + CASES,
                        encoding='utf-8')

        def boot(case, hash_result=sha_success):
            nonlocal sha_result
            sha_result = hash_result
            run_c_checks(path, [case], native=True)

        boot('expect_first_hash_io', 0)
        assert not disk
        boot('test_open_list_part')
        boot('test_session')
        locked = disk.copy()
        boot('test_reply_trace')
        boot('test_locked_list_parts')
        assert all(b'A7k3P9x2Qm' not in record for record in locked.values())
        for failed_hash in (0, -1):
            boot('expect_io', failed_hash)
            assert disk == locked
        for preserve in ('test_unauthorized_unbind', 'test_authorized_unbind', 'test_format_failure'):
            boot(preserve)
            assert disk == locked
            boot('expect_locked')
        boot('test_format_success')
        boot('expect_open')
        disk = locked.copy()
        del disk[172]
        boot('expect_io')
    print('PASS: file-lock session, reply/ATT traces, JL list callbacks, stale work, unbind preserves lock, format-only clear and incomplete VM')


if __name__ == '__main__':
    main()
