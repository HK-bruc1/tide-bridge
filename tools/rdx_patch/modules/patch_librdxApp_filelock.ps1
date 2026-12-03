function Set-RdxLockFunction {
    param($Ir, $Name, [scriptblock]$Edit)
    $old = Get-RdxDownloadFunction $Ir $Name
    $keepLocations = $Name -in @('rdx_protocol_recieve_data_handle_admitted',
        'rdx_protocol_packet_recv', 'rdx_protocol_recv_task', '_rdx_protocol_handle_recordDatInfo_req',
        'rdx_protocol_handle_recordFileData_req_loop', 'rdx_protocol_try_resume_transfer_on_timeout',
        'rdx_protocol_send_prepared_data', 'rdx_uxfile_sd_format_ready')
    $body = if ($keepLocations) { $old } else { Clear-RdxDownloadMetadata $old }
    $new = & $Edit $body
    if ($body -ceq $new) { throw "Unchanged file-lock ABI: $Name" }
    if ($keepLocations) {
        $lines = $new -split "`n"
        $location = $null
        for ($index = $lines.Count - 1; $index -ge 0; --$index) {
            if ($lines[$index] -match '!dbg (!\d+)') { $location = $Matches[1] }
            elseif ($location -and $lines[$index] -match '\bcall\b.*@rdx_file_(lock|download)_') {
                $lines[$index] += ", !dbg $location"
            }
        }
        $new = $lines -join "`n"
    }
    return (Replace-ExactlyOnce $Ir $old $new "file-lock $Name")
}

function Update-RdxFileLockUxIr {
    param($Ir)
    $Ir = Replace-ExactlyOnce $Ir '  call void @rdx_protocol_record_file_info_indicate()' @'
  %lock_ticket = load i32, i32* %12, align 4
  call void @rdx_file_lock_list_worker(i32 %lock_ticket)
'@ 'GETLIST posted authorization'
    $Ir = Set-RdxLockFunction $Ir 'rdx_uxfile_sd_format_ready' {
        param($body)
        Replace-ExactlyOnce $body '  %rdx_format_ok = and i1 %rdx_marker_ok, %rdx_index_ok' @'
  %storage_ok = and i1 %rdx_marker_ok, %rdx_index_ok
  %storage_result = zext i1 %storage_ok to i32
  %lock_result = call i32 @rdx_file_lock_format_result(i32 %storage_result)
  %rdx_format_ok = icmp ne i32 %lock_result, 0
'@ 'commit clear before final format response'
    }
    $old = Get-RdxDownloadFunction $Ir 'rdx_uxfile_datFileInfo_sendBuf_free'
    $Ir = Replace-ExactlyOnce $Ir $old @'
define void @rdx_uxfile_datFileInfo_sendBuf_free() {
  call void bitcast (void (...)* @local_irq_disable to void ()*)()
  %slot = getelementptr inbounds %struct.uxfile_datfile_info_t, %struct.uxfile_datfile_info_t* @uxDatFileInfo, i32 0, i32 0
  %data = load i8*, i8** %slot, align 4
  store %struct.uxfile_datfile_info_t zeroinitializer, %struct.uxfile_datfile_info_t* @uxDatFileInfo, align 4
  call void bitcast (void (...)* @local_irq_enable to void ()*)()
  %allocated = icmp ne i8* %data, null
  br i1 %allocated, label %dispose, label %done
dispose:
  call void @free(i8* %data)
  br label %done
done:
  ret void
}
'@ 'detach the buffer once and reset the complete BLE list descriptor'
    $Ir += @'

declare void @rdx_file_lock_list_worker(i32)
declare i32 @rdx_file_lock_format_result(i32)
declare void @local_irq_disable(...)
declare void @local_irq_enable(...)
'@
    return $Ir
}

function Update-RdxFileLockProtocolIr {
    param($Ir)
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_packet_recv' {
        param($body)
        $body = Replace-ExactlyOnce $body '  %14 = tail call i8* @malloc(i32 %9)' @'
  %stamped_length = add nuw i32 %9, 9
  %14 = tail call i8* @malloc(i32 %stamped_length)
'@ 'allocate immutable receive stamp'
        Replace-ExactlyOnce $body '  store i32 %9, i32* %19, align 4' @'
  %stamp_tail = getelementptr inbounds i8, i8* %14, i32 %9
  call void @rdx_file_lock_rx_stamp(i8* %stamp_tail)
  store i32 %stamped_length, i32* %19, align 4
'@ 'preserve original wire length and owner'
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_recv_task' {
        param($body)
        Replace-ExactlyOnce $body '@rdx_protocol_recieve_data_handle(i8* %12, i16 zeroext %14)' `
            '@rdx_file_lock_dispatch(i8* %12, i32 %13)' 'dispatch original receive stamp'
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_recieve_data_handle_admitted' {
        param($body)
        $body = Replace-ExactlyOnce $body '  %rdx_flashnote_cmd = alloca i8, align 1' @'
  %filelock = call i32 @rdx_file_lock_raw(i8* %0, i16 zeroext %1)
  %handled = icmp ne i32 %filelock, 0
  br i1 %handled, label %798, label %other_commands
other_commands:
  %rdx_flashnote_cmd = alloca i8, align 1
'@ 'strict raw command after existing transport and OTA gates'
        foreach ($reg in @(210,439,628)) {
            $listing = if ($reg -eq 628) { 0 } else { 1 }
            $anchor = "  %$reg = tail call fastcc zeroext i1 @_rdx_is_storage_busy()"
            $body = Replace-ExactlyOnce $body $anchor @"
  %admit$reg = call i32 @rdx_file_lock_list_admit(i32 $listing)
  %allowed$reg = icmp ne i32 %admit$reg, 0
  br i1 %allowed$reg, label %list$reg, label %798
list${reg}:
$anchor
"@ "check list before ACK $reg"
        }
        $anchor = '  %218 = tail call fastcc zeroext i1 @_rdx_is_storage_busy()'
        $body = Replace-ExactlyOnce $body $anchor @"
  %access = call i32 @rdx_file_download_lock_gate(i8* %0, i16 zeroext %1)
  switch i32 %access, label %download_normal [i32 1, label %798 i32 2, label %220]
download_normal:
$anchor
"@ 'opusfile access precedes busy response'
        $body = Replace-ExactlyOnce $body 'call void @rdx_protocol_file_list_ack_indicate(i8 zeroext 0)' `
            'call void @rdx_file_lock_list_ack(i8 zeroext 0)' 'scope successful GETLIST acknowledgement'
        Replace-ExactlyOnce $body 'i32 (i8*, i32, ...) @rdx_adv_uxfile_post(' `
            'i32 @rdx_file_lock_post_list(' 'lease through UXFILE queue'
    }
    $Ir = Set-RdxLockFunction $Ir '_rdx_protocol_handle_recordDatInfo_req' {
        param($body)
        Replace-ExactlyOnce $body '  %64 = call i32 @os_taskq_post_type(' `
            '  %64 = call i32 @rdx_file_lock_post_part(' 'lease through list part callback'
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_recordDatFileInfo_indicateByRequestNum' {
        param($body)
        $body = Replace-ExactlyOnce $body '@rdx_protocol_recordDatFileInfo_indicateByRequestNum(i32, i32)' `
            '@rdx_file_lock_list_part(i32, i32, i32 %ticket)' 'list part scoped body'
        Replace-ExactlyOnce $body '@rdx_protocol_packet_send(i8* nonnull %39, i16 zeroext %59)' `
            '@rdx_file_lock_list_packet(i8* nonnull %39, i16 zeroext %59, i32 %ticket)' 'tag list data'
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_record_file_info_indicate_admitted' {
        param($body)
        $body = $body.Replace('@rdx_protocol_record_file_info_indicate_admitted()', '@rdx_protocol_record_file_info_indicate_admitted(i32 %ticket)')
        foreach ($reg in @(21,27)) {
            $body = Replace-ExactlyOnce $body "@rdx_protocol_packet_send(i8* nonnull %2, i16 zeroext %$reg)" `
                "@rdx_file_lock_list_packet(i8* nonnull %2, i16 zeroext %$reg, i32 %ticket)" 'tag flist response'
        }
        $body
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_record_file_info_indicate' {
        param($body)
        $body.Replace('@rdx_protocol_record_file_info_indicate()', '@rdx_file_lock_list_info(i32 %ticket)').Replace(
            '@rdx_protocol_record_file_info_indicate_admitted()', '@rdx_protocol_record_file_info_indicate_admitted(i32 %ticket)')
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_recordFileData_indicateByRequestNum_ble' {
        param($body)
        Replace-ExactlyOnce $body '@rdx_protocol_send_bulk_data(i8* nonnull %115' `
            '@rdx_file_download_enqueue(i8* nonnull %115' 'tag downloaded frames'
    }
    foreach ($loopProducer in @('rdx_protocol_handle_recordFileData_req_loop', 'rdx_protocol_try_resume_transfer_on_timeout')) {
        $Ir = Set-RdxLockFunction $Ir $loopProducer {
            param($body)
            if ($loopProducer -eq 'rdx_protocol_handle_recordFileData_req_loop') {
                $anchor = '  store i16 0, i16* @wifi_highest_sent_pack, align 2'
                $body = Replace-ExactlyOnce $body $anchor ("  call void @rdx_file_download_loop_start()`n" + $anchor) 'continuous download authorization'
            }
            Replace-ExactlyOnce $body 'i32 (i8*, i32, ...) @os_taskq_post_msg(' `
                'i32 @rdx_file_download_loop_post(' 'post continuous download with original ticket'
        }
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_send_task' {
        param($body)
        Replace-ExactlyOnce $body '  call void @rdx_protocol_recordFileData_indicateByRequestNum(%struct.ReqFileInfo* %14)' @'
  %serial_ptr = getelementptr inbounds [16 x i32], [16 x i32]* %2, i32 0, i32 2
  %ticket_ptr = getelementptr inbounds [16 x i32], [16 x i32]* %2, i32 0, i32 3
  %serial = load i32, i32* %serial_ptr, align 4
  %ticket = load i32, i32* %ticket_ptr, align 4
  call void @rdx_file_download_loop_run(%struct.ReqFileInfo* %14, i32 %serial, i32 %ticket)
'@ 'check before opening continuous download'
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_send_prepared_data' {
        param($body)
        Replace-ExactlyOnce $body '@rdx_protocol_send_bulk_data(i8* %29' `
            '@rdx_file_download_loop_enqueue(i8* %29' 'tag prepared recording data'
    }
    $Ir = Set-RdxLockFunction $Ir 'rdx_protocol_send_bulk_data' {
        param($body)
        $body = Replace-ExactlyOnce $body '@rdx_protocol_send_bulk_data(i8*, i32, i1 zeroext)' `
            '@rdx_protocol_send_bulk_data_scoped(i8*, i32, i1 zeroext, i32 %ticket)' 'bulk descriptor ticket'
        Replace-ExactlyOnce $body 'store i32 0, i32* %35, align 4' 'store i32 %ticket, i32* %35, align 4' 'reserved descriptor word'
    }
    $Ir = Set-RdxLockFunction $Ir '_rdx_protocol_ble_send' {
        param($body)
        $body = Replace-ExactlyOnce $body '  store i1 true, i1* @g_send_ctx.0, align 4' @'
  %scope_field = getelementptr inbounds i8, i8* %43, i32 12
  %scope_ptr = bitcast i8* %scope_field to i32*
  %scope = load i32, i32* %scope_ptr, align 4
  store i32 %scope, i32* @rdx_frame_ticket, align 4
  store i1 true, i1* @g_send_ctx.0, align 4
'@ 'bind active frame to descriptor'
        $body = Replace-ExactlyOnce $body '  %124 = sub i32 %114, %115' @'
  %frame_ticket = load i32, i32* @rdx_frame_ticket, align 4
  %frame_ok = call i32 @rdx_file_lock_bulk_allowed(i32 %frame_ticket, i32 %115)
  %send_it = icmp ne i32 %frame_ok, 0
  br i1 %send_it, label %frame_send, label %136
frame_send:
  %124 = sub i32 %114, %115
'@ 'drop unsent stale frame, finish only original session'
        $body = Replace-ExactlyOnce $body '  %129 = tail call i32 @rdx_ble_server_send(i8* %128, i32 %127)' @'
  %129 = call i32 @rdx_file_lock_bulk_send(i8* %128, i32 %127, i32 %frame_ticket, i32 %115)
  %stale = icmp eq i32 %129, -32001
  br i1 %stale, label %136, label %frame_result
frame_result:
'@ 'never treat a discarded first chunk as a started frame'
        $release = '  %137 = load i8*, i8** @g_send_ctx.1, align 4'
        $body = Replace-ExactlyOnce $body $release ("  call void @rdx_file_download_lock_changed()`n" + $release) 'finish revoked download at actual frame boundary'
        Replace-ExactlyOnce $body '@rdx_ble_server_send(i8* %43, i32 %41)' `
            '@rdx_file_lock_send_queued(i8* %43, i32 %41)' 'unwrap scoped queue packets before ATT'
    }
    $ack = Clear-RdxDownloadMetadata (Get-RdxDownloadFunction $Ir 'rdx_protocol_file_list_ack_indicate')
    $ack = $ack.Replace('@rdx_protocol_file_list_ack_indicate(', '@rdx_file_lock_list_ack(')
    $ack = Replace-ExactlyOnce $ack '  %11 = call i32 @rdx_protocol_packet_send(i8* nonnull %3, i16 zeroext %10)' @'
  %ticket = call i32 @rdx_file_lock_rx_ticket()
  %11 = call i32 @rdx_file_lock_list_packet(i8* nonnull %3, i16 zeroext %10, i32 %ticket)
'@ 'stamp successful getlist response'
    $Ir += "`n" + $ack
    $Ir += @'

@rdx_frame_ticket = internal global i32 0, align 4
declare void @rdx_file_lock_rx_stamp(i8*)
declare void @rdx_file_lock_dispatch(i8*, i32)
declare i32 @rdx_file_lock_raw(i8*, i16 zeroext)
declare i32 @rdx_file_lock_list_admit(i32)
declare i32 @rdx_file_lock_rx_ticket()
declare i32 @rdx_file_lock_post_list(i8*, i32, i32)
declare i32 @rdx_file_lock_post_part(i8*, i32, i32, i32*)
declare i32 @rdx_file_lock_list_packet(i8*, i16 zeroext, i32)
declare i32 @rdx_file_lock_send_queued(i8*, i32)
declare i32 @rdx_file_lock_bulk_allowed(i32, i32)
declare i32 @rdx_file_lock_bulk_send(i8*, i32, i32, i32)
declare i32 @rdx_file_download_lock_gate(i8*, i16 zeroext)
declare void @rdx_file_download_lock_changed()
declare i32 @rdx_file_download_enqueue(i8*, i32, i1 zeroext)
declare i32 @rdx_file_download_revoke_state(i32)
declare void @rdx_file_download_loop_start()
declare i32 @rdx_file_download_loop_post(i8*, i32, %struct.ReqFileInfo*)
declare void @rdx_file_download_loop_run(%struct.ReqFileInfo*, i32, i32)
declare i32 @rdx_file_download_loop_enqueue(i8*, i32, i1 zeroext)

define void @rdx_protocol_lock_list_cancel() {
  call fastcc void @rdx_protocol_datFileData_sendpending_timer_stop()
  call void @rdx_uxfile_datFileInfo_sendBuf_free()
  ret void
}

define void @rdx_protocol_recordDatFileInfo_indicateByRequestNum(i32 %pack, i32 %result) {
  %ticket = call i32 @rdx_file_lock_rx_ticket()
  %allowed = icmp ne i32 %ticket, 0
  br i1 %allowed, label %run, label %done
run:
  call void @rdx_file_lock_list_part(i32 %pack, i32 %result, i32 %ticket)
  br label %done
done:
  ret void
}

define void @rdx_protocol_record_file_info_indicate() {
  %ticket = call i32 @rdx_file_lock_rx_ticket()
  %allowed = icmp ne i32 %ticket, 0
  br i1 %allowed, label %run, label %done
run:
  call void @rdx_file_lock_list_info(i32 %ticket)
  br label %done
done:
  ret void
}

define i32 @rdx_protocol_send_bulk_data(i8* %data, i32 %len, i1 zeroext %copy) {
  %result = call i32 @rdx_protocol_send_bulk_data_scoped(i8* %data, i32 %len, i1 zeroext %copy, i32 0)
  ret i32 %result
}

define i32 @rdx_protocol_download_revoke_try(i32 %gen) {
  %lock = call i32 @os_mutex_pend(%struct.OS_SEM* @file_trans_mutex, i32 0)
  %state = call i32 @rdx_file_download_revoke_state(i32 %gen)
  %stop = icmp eq i32 %state, 1
  br i1 %stop, label %cleanup, label %done
cleanup:
  call void @rdx_protocol_download_cleanup()
  br label %done
done:
  %unlock = call i32 @os_mutex_post(%struct.OS_SEM* @file_trans_mutex)
  %retry = icmp eq i32 %state, 2
  %result = zext i1 %retry to i32
  ret i32 %result
}
'@
    return $Ir
}
