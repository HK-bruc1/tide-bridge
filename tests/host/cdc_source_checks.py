"""Run the production CDC recording worker with deterministic I/O completion."""
import ctypes
import os
import re
import subprocess
import tempfile
from pathlib import Path

from llvmlite import binding as llvm
from host_c_test_lib import ROOT, run_c_checks


STUBS = r'''
typedef unsigned char u8;
typedef unsigned int u32;
#define RDX_FILE_LOCKED 10
#define rdx_cdc_source_begin(sn,name) rdx_cdc_source_start(port_generation,access_ticket,sn,name)
#define rdx_cdc_source_list_begin() rdx_cdc_source_begin(0,"")
static u32 access_ticket=1, port_generation=1;
u32 factory_cdc_generation(void) { return port_generation; }
int rdx_file_lock_valid(u32 ticket) { return ticket && ticket==access_ticket; }
int rdx_file_lock_acquire(u32 ticket) { return rdx_file_lock_valid(ticket); }
void rdx_file_lock_release(void) {}
typedef unsigned long long size_t;
typedef int FILE;
typedef int OS_SEM;
#define NULL ((void *)0)
#define TCFG_T2620_CDC_FILE_ENABLE 1
#define MIN(first,second) ((first)<(second)?(first):(second))
void *memcpy(void *,const void *,size_t);
void *memset(void *,int,size_t);
int memcmp(const void *,const void *,size_t);
char *strcpy(char *,const char *);
void rdx_cdc_source_service(void);
void rdx_cdc_source_cancel(void);
void rdx_cdc_source_release(void);
static u32 now, position, file_size = 10000;
static int lease, releases, handles, closes, reads, wakes, blocked, shutdown;
static int open_result, read_failure, close_failure, task_failure, acquire_failure;
static int cancel_read, detach_open, close_timeout;
static int worker_stalled;
static int list_opens, late_conflict;
static void source_work(void);
void local_irq_disable(void) {}
void local_irq_enable(void) {}
u32 sys_timer_get_ms(void) { return now; }
void rdx_factory_cdc_wake(void) { ++wakes; }
int rdx_dut_is_in_mode(void) { return 0; }
int rdx_factory_audio_owned(void) { return 0; }
u8 host_ble_list_loading(void);
void host_ble_list_seed(void);
void host_ble_list_finish(void);
int rdx_app_cdc_file_is_busy(void) { return lease || host_ble_list_loading(); }
int rdx_app_cdc_file_conflict(void) { return late_conflict; }
int rdx_storage_lifecycle_business_blocked(void) { return blocked; }
int rdx_dip_switch_shutdown_pending(void) { return shutdown; }
void rdx_app_emmc_poweroff_check_timer_stop(void) {}
int os_sem_create(OS_SEM *sem,int value) { return 0; }
int os_sem_del(OS_SEM *sem,int value) { return 0; }
int os_sem_post(OS_SEM *sem) { return 0; }
int os_sem_pend(OS_SEM *sem,int value) { return 0; }
int os_task_create(void (*worker)(void *),void *arg,int priority,int stack,int queue,const char *name) {
    return task_failure;
}
void os_time_dly(int ticks) { now+=10; if(!worker_stalled) source_work(); }
int rdx_record_format_download_acquire(void) {
    if(acquire_failure || lease) return -1;
    lease=1; return 0;
}
void rdx_record_format_download_release(void) { lease=0; ++releases; }
int rdx_record_format_download_open(u32 sn,const char *name,void **handle,u32 *size) {
    *handle=NULL; *size=0;
    if(detach_open) rdx_cdc_source_release();
    if(open_result) return open_result;
    *handle=(void *)1; *size=file_size; ++handles; position=0; return 0;
}
int rdx_record_format_download_list_open(void **handle,u32 *size) {
    ++list_opens;
    int result=rdx_record_format_download_open(0,"",handle,size);
    if(!result) *size=2;
    return result;
}
int fread(void *data,int unit,u32 length,FILE *handle) {
    ++reads;
    if(cancel_read) rdx_cdc_source_cancel();
    if(read_failure) return -1;
    for(u32 index=0;index<length;++index) ((u8 *)data)[index]=(u8)((position+index)*19+7);
    position+=length; return length;
}
int fclose(FILE *handle) {
    ++closes;
    if(close_timeout) { now+=3000; rdx_cdc_source_service(); }
    if(close_failure) return -1;
    --handles; return 0;
}
'''

TESTS = r'''
#define CHECK(value) do { if(!(value)) return __LINE__; } while(0)
static u8 received[10000], block[4096];
static int check_stream_query(int expected) {
    u8 snapshot[sizeof(source)]; memcpy(snapshot,&source,sizeof(source));
    int old_wakes=wakes, old_releases=releases, old_lease=lease;
    int old_handles=handles, old_reads=reads, old_closes=closes;
    CHECK(!!rdx_cdc_source_stream_blocked()==expected);
    CHECK(!memcmp(snapshot,&source,sizeof(source)));
    CHECK(wakes==old_wakes && releases==old_releases && lease==old_lease);
    CHECK(handles==old_handles && reads==old_reads && closes==old_closes);
    return 0;
}
static void reset(void) {
    access_ticket=port_generation=1;
    memset(&source,0,sizeof(source));
    now=position=0;
    file_size=10000;
    lease=releases=handles=closes=reads=wakes=blocked=shutdown=0;
    open_result=read_failure=close_failure=task_failure=acquire_failure=0;
    cancel_read=detach_open=close_timeout=0;
    worker_stalled=list_opens=late_conflict=0;
}
int test_source_stream(void) {
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc123.raw") && lease);
    CHECK(!check_stream_query(0));
    source_work();
    CHECK(!check_stream_query(0));
    CHECK(handles==1 && reads==2 && source.ready[0] && source.ready[1] && !source.closed);
    u32 length=0, size=0, offset=0;
    for(int attempt=0;attempt<3;++attempt) {
        CHECK(rdx_cdc_source_take(block,&length,&size)==1 && size==10000);
        memcpy(received+offset,block,length); offset+=length;
        CHECK(!check_stream_query(0));
        source_work();
    }
    CHECK(offset==10000 && !handles && closes==1 && source.closed==1 && lease);
    CHECK(!check_stream_query(0));
    for(u32 index=0;index<offset;++index) CHECK(received[index]==(u8)(index*19+7));
    CHECK(rdx_cdc_source_take(block,&length,&size)==0);
    rdx_cdc_source_release(); rdx_cdc_source_service();
    CHECK(!source.busy && !lease && releases==1);
    rdx_cdc_source_release(); CHECK(releases==1);
    CHECK(!rdx_cdc_source_begin(7,"abc123.raw"));
    CHECK(!rdx_cdc_source_shutdown() && !lease && !handles);
    reset(); CHECK(!rdx_cdc_source_list_begin() && lease);
    source_work();
    CHECK(list_opens==1 && source.closed==1 && !handles && lease);
    CHECK(rdx_cdc_source_take(block,&length,&size)==1 && length==2 && size==2);
    rdx_cdc_source_release();
    CHECK(!lease && releases==1);
    return 0;
}
int test_source_large_stream(void) {
    reset(); file_size=143340000; now=0xfffff000u;
    CHECK(!rdx_cdc_source_begin(7,"abc123.raw"));
    source_work();
    u32 offset=0, size=0, length=0, started=now;
    while(offset<file_size) {
        CHECK(rdx_cdc_source_take(block,&length,&size)==1 && size==file_size);
        CHECK(length && length<=4096 && length<=file_size-offset);
        CHECK(block[0]==(u8)(offset*19+7));
        CHECK(block[length-1]==(u8)((offset+length-1)*19+7));
        offset+=length; now+=20;
        rdx_cdc_source_service(); source_work();
        CHECK(!source.error && lease);
    }
    CHECK(source.offset==file_size && source.closed==1 && !handles && closes==1);
    CHECK((u32)(now-started)>120000);
    rdx_cdc_source_release(); CHECK(!lease && !source.busy && releases==1);
    return 0;
}
int test_source_late_completion(void) {
    for(int detach=0;detach<=1;detach++) {
        reset(); CHECK(!rdx_cdc_source_list_begin());
        if(detach) ++port_generation; else ++access_ticket;
        source_work(); CHECK(!list_opens && !reads);
        rdx_cdc_source_release(); CHECK(!lease);
    }
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw"));
    detach_open=1; source_work(); rdx_cdc_source_service();
    CHECK(!source.busy && !handles && !reads && closes==1 && releases==1);
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw"));
    cancel_read=1; source_work();
    CHECK(!source.ready[0] && !source.ready[1] && !handles && source.closed==1);
    rdx_cdc_source_release(); CHECK(!lease && releases==1);
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw")); source_work();
    rdx_cdc_source_release(); CHECK(source.busy && lease);
    CHECK(!check_stream_query(1));
    CHECK(rdx_cdc_source_begin(8,"def.raw")==2);
    source_work(); rdx_cdc_source_service();
    CHECK(!source.busy && releases==1 && !handles);
    return 0;
}
int test_source_faults(void) {
    u32 length,size;
    reset(); open_result=-3; CHECK(!rdx_cdc_source_begin(7,"abc.raw")); source_work();
    CHECK(rdx_cdc_source_take(block,&length,&size)==-3 && source.closed==1);
    CHECK(!check_stream_query(1));
    rdx_cdc_source_release(); CHECK(!lease && releases==1);
    reset(); read_failure=1; CHECK(!rdx_cdc_source_begin(7,"abc.raw")); source_work();
    CHECK(rdx_cdc_source_take(block,&length,&size)==-5 && !handles && closes==1);
    CHECK(!check_stream_query(1));
    rdx_cdc_source_release(); CHECK(!lease);
    reset(); close_failure=1; CHECK(!rdx_cdc_source_begin(7,"abc.raw")); source_work();
    rdx_cdc_source_release(); source_work(); rdx_cdc_source_service();
    CHECK(source.closed==2 && source.busy && lease && releases==0 && closes==1);
    CHECK(!check_stream_query(1));
    CHECK(rdx_cdc_source_shutdown()<0 && closes==1);
    CHECK(rdx_cdc_source_begin(7,"abc.raw")==8);
    reset(); open_result=-2; CHECK(!rdx_cdc_source_begin(7,"abc.raw")); source_work();
    rdx_cdc_source_release(); CHECK(source.closed==2 && source.busy && lease);
    reset(); close_timeout=1; CHECK(!rdx_cdc_source_begin(7,"abc.raw")); source_work();
    rdx_cdc_source_cancel(); source_work();
    CHECK(source.error==7 && source.closed==1 && !handles);
    rdx_cdc_source_release(); CHECK(!lease);
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw"));
    source_operation(1); now=7999; rdx_cdc_source_service(); CHECK(!source.error);
    CHECK(!check_stream_query(0));
    now=8000; CHECK(!check_stream_query(1)); /* Query rejects even before timeout service. */
    now=8000; rdx_cdc_source_service(); CHECK(source.error==7 && source.abort && lease);
    rdx_cdc_source_release(); CHECK(source.busy);
    source_work(); rdx_cdc_source_service(); CHECK(!source.busy && !lease);
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw")); worker_stalled=1;
    CHECK(rdx_cdc_source_shutdown()<0 && now==500 && source.busy && lease);
    worker_stalled=0; source_work(); rdx_cdc_source_service(); CHECK(!source.busy && !lease);
    return 0;
}
int test_source_admission(void) {
    reset(); blocked=1; CHECK(rdx_cdc_source_begin(7,"abc.raw")==8 && !lease);
    reset(); shutdown=1; CHECK(rdx_cdc_source_begin(7,"abc.raw")==8 && !lease);
    reset(); task_failure=1; CHECK(rdx_cdc_source_begin(7,"abc.raw")==8 && !lease);
    reset(); acquire_failure=1; CHECK(rdx_cdc_source_begin(7,"abc.raw")==2 && !lease);
    reset(); late_conflict=1;
    CHECK(rdx_cdc_source_begin(7,"abc.raw")==2 && !lease && releases==1);
    CHECK(!source.busy && !handles && !reads);
    late_conflict=0; CHECK(!rdx_cdc_source_begin(7,"abc.raw"));
    CHECK(!rdx_cdc_source_shutdown());
    reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw"));
    CHECK(rdx_cdc_source_begin(8,"def.raw")==2);
    CHECK(!rdx_cdc_source_shutdown() && !lease && !handles);
    return 0;
}
int test_ble_list_handoff(void) {
    reset();
    host_ble_list_seed();
    CHECK(host_ble_list_loading() && rdx_cdc_source_list_begin()==2 && !lease);
    host_ble_list_finish();
    CHECK(rdx_cdc_source_list_begin()==0 && lease);
    source_work();
    CHECK(list_opens==1 && source.opened && source.size==2);
    CHECK(!rdx_cdc_source_shutdown() && !lease);
    host_ble_list_finish();
    access_ticket=0;
    CHECK(rdx_cdc_source_list_begin()==RDX_FILE_LOCKED && !lease);
    return 0;
}
int test_source_query_deadlines_and_stale_error(void) {
    reset(); source.error=7; source.closed=2;
    CHECK(!check_stream_query(0)); /* A released reader has no quarantine ownership. */
    for(int operation=1;operation<=3;++operation) {
        reset(); CHECK(!rdx_cdc_source_begin(7,"abc.raw"));
        now=0xfffff000u; source_operation(operation);
        int deadline=operation==1?8000:3000;
        now+=deadline-1; CHECK(!check_stream_query(0));
        ++now; CHECK(!check_stream_query(1));
        CHECK(!source.error && !source.abort && lease && !releases);
    }
    return 0;
}
'''


def list_cleanup_runtime(folder):
    archive = os.environ.get('RDX_TEST_ARCHIVE', str(folder / 'librdxApp_patched.a'))
    member = subprocess.check_output(
        ['C:/JL/pi32/bin/llvm-ar.exe', 'p', archive, 'rdx_uxfile.c.o'], timeout=60)
    ir = subprocess.run(['C:/JL/pi32/bin/opt.exe', '-strip-debug', '-S', '-o', '-', '-'],
                        input=member, check=True, capture_output=True, timeout=60).stdout.decode()
    descriptor = re.search(r'^%struct\.uxfile_datfile_info_t = type .+$', ir, re.M)[0]
    fixture = descriptor + r'''
@list_byte = global i8 0
@uxDatFileInfo = global %struct.uxfile_datfile_info_t zeroinitializer
@frees = global i32 0
define void @host_ble_list_seed() {
 store %struct.uxfile_datfile_info_t { i8* @list_byte, i32 486, i32 26, i32 460, i32 2, i32 2, i32 1, i8 1 }, %struct.uxfile_datfile_info_t* @uxDatFileInfo
 ret void
}
define void @local_irq_disable(...) { ret void }
define void @local_irq_enable(...) { ret void }
define internal void @free(i8* %buffer) {
 %previous = load i32, i32* @frees
 %count = add i32 %previous, 1
 store i32 %count, i32* @frees
 ret void
}
'''
    for name in ('rdx_uxfile_datFileInfo_sendBuf_free', 'rdx_uxfile_is_datFileInfo_loading'):
        body = re.search(r'^define [^\n]*@' + name + r'\(.*?^}', ir, re.M | re.S)[0]
        fixture += re.sub(r', ![\w.]+ !\d+| #\d+', '', body) + '\n'
    llvm.initialize_native_target()
    llvm.initialize_native_asmprinter()
    target = llvm.Target.from_default_triple().create_target_machine()
    module = llvm.parse_assembly(fixture)
    module.triple = llvm.get_default_triple()
    module.data_layout = str(target.target_data)
    module.verify()
    engine = llvm.create_mcjit_compiler(module, target)
    engine.finalize_object()
    return engine


def run_source_checks():
    folder = ROOT / 'SDK/apps/common/third_party_profile/rdx_protocol'
    engine = list_cleanup_runtime(folder)
    llvm.add_symbol('host_ble_list_seed', engine.get_function_address('host_ble_list_seed'))
    llvm.add_symbol('host_ble_list_loading', engine.get_function_address('rdx_uxfile_is_datFileInfo_loading'))
    llvm.add_symbol('host_ble_list_finish', engine.get_function_address('rdx_uxfile_datFileInfo_sendBuf_free'))
    source = re.sub(r'^#include.*$', '', (folder / 'rdx_cdc_source.c').read_text(encoding='utf-8'), flags=re.M)
    with tempfile.TemporaryDirectory(prefix='cdc_source_') as directory:
        path = Path(directory) / 'source.c'
        path.write_text(STUBS + source + TESTS, encoding='utf-8')
        run_c_checks(path, ('test_ble_list_handoff', 'test_source_stream', 'test_source_large_stream',
                           'test_source_late_completion', 'test_source_faults', 'test_source_admission',
                           'test_source_query_deadlines_and_stale_error'), native=True)
    assert ctypes.c_int.from_address(engine.get_global_value_address('frees')).value == 1
    fields_size = ctypes.sizeof(ctypes.c_void_p) + 6 * ctypes.sizeof(ctypes.c_uint32) + 1
    assert ctypes.string_at(engine.get_global_value_address('uxDatFileInfo'), fields_size) == bytes(fields_size)
    print('PASS: BLE list cleanup to CDC admission, double buffer, late open/read, close quarantine, deadlines, shutdown')
