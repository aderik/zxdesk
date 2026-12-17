; Resize in cells. Commit on release, keeping allocations out of
; pointer-motion frames. Minimum frame is 6 x 4 cells; the Commander's
; is CMDW x CMDMINH, its two panes whole and in the picker one file
; row, the status and [OPEN] (lf-1949).
RszStart:
                ld      a,1
                ld      (Resizing),a
                ret
RszEnd:
                ld      a,(Resizing)
                or      a
                ret     z
                xor     a
                ld      (Resizing),a
                call    RowsLiveText            ; the desktop decided at the end
                ld      hl,(WinX)
                ld      (RszWasXY),hl
                ld      hl,(WinW)
                ld      (RszWasWH),hl
                push    hl
                call    RszIsCmd
                ld      bc,$0604                ; B = the least width, C = height
                jr      nz,RszLeast
                ld      bc,CMDW*256+CMDMINH
RszLeast:
                push    bc
                ld      a,(PtrX)
                srl     a
                srl     a
                srl     a
                ld      hl,WinX
                sub     (hl)
                call    RszClamp
                ld      (WinW),a
                pop     bc
                ld      a,c
                push    af                      ; the least height
                ld      b,c
                ld      a,(PtrY)
                srl     a
                srl     a
                srl     a
                ld      hl,WinY
                sub     (hl)
                call    RszClamp
                ld      b,a
                ld      a,WINBOTTOM
                sub     (hl)
                cp      b
                jr      c,RszHeight
                ld      a,b
RszHeight:
                pop     bc                      ; B = the least height
                cp      b
                jr      nc,RszAlloc
                ld      a,b
RszAlloc:
                ld      (WinH),a
                call    WndAllocBuf
                pop     hl
                push    hl                      ; the old size, for RszDraw
                jr      nc,RszPaint
                ; Free-before-allocate guarantees the old size fits again.
                ld      (WinW),hl
                call    WndAllocBuf
RszPaint:
                ; A three-row clock may start on row 20. Keep the minimum
                ; height on screen by moving up after allocation succeeds
                ; (or after restoring the original size on failure).
                ld      a,WINBOTTOM
                ld      hl,WinH
                sub     (hl)
                ld      hl,WinY
                cp      (hl)
                jr      nc,RszLeft
                ld      (hl),a
RszLeft:
                ; And the width: a Commander tiled 16 wide at column 16
                ; takes its 30 columns from further left.
                ld      a,SCRCOLS
                ld      hl,WinW
                sub     (hl)
                ld      hl,WinX
                cp      (hl)
                jr      nc,RszDraw
                ld      (hl),a
RszDraw:
                ; Allocated now; WinRedraw composes the replacement next
                ; frame and blits it the frame after. Allocation plus the
                ; compose of a 24 by 17 notepad measured 15.9 ms on the
                ; 60 Hz machine, the whole frame, and combining the compose
                ; with the desktop restoration exceeded NTSC before that.
                ; Smaller in either direction, a notepad's view follows
                ; the caret at the new size, as after a key (lf-1555).
                ; Larger, it stays where the scroll bar left it, but the
                ; empty lines below the text no longer hold it out of
                ; view: after 6x4 and back the top had stayed at the
                ; small size's, over empty rows (lf-1565 with WRAP,
                ; lf-1571 without).
                pop     bc
                ld      hl,(WinApp)
                ld      de,AppNote
                or      a
                sbc     hl,de
                jr      nz,RszCompose
                ld      hl,(WinW)
                ld      a,l
                cp      c
                jr      c,RszShrunk
                ld      a,h
                cp      b
                jr      c,RszShrunk
                ld      a,l
                cp      c
                jr      nz,RszGrown
                ld      a,h
                cp      b
                jr      z,RszCompose            ; the same size
RszGrown:
                ld      a,(WndCur)
                inc     a
                or      $80                     ; NoteDraw: fit the end
                ld      (NoteFollow),a
                jr      RszCompose
RszShrunk:
                call    NoteScroll
RszCompose:
                ; The Commander's pages read again for its new rows, each
                ; pane's top from its selection (lf-1949).
                call    RszIsCmd
                call    z,CmdResized
                ld      a,(WndCur)              ; a key in this frame may select
                ld      (RszSlot),a             ; another before the compose
                ld      a,3
                ld      (Resizing),a
                ; A grow where it stood uncovers nothing: the shadow under
                ; it is as it was, so its rows are blitted over it without
                ; the desktop, as WndOpen's are. Under a Commander grown to
                ; 30x22 the desktop was 5.1 ms of a 16.5 ms frame at 60 Hz
                ; (lf-1949). Smaller or moved, the desktop is painted again.
                ld      hl,(RszWasXY)
                ld      de,(WinX)
                or      a
                sbc     hl,de
                jp      nz,RowsAddLive
                ld      a,(RszWasWH)
                ld      hl,WinW
                cp      (hl)
                jr      z,RszWide
                jp      nc,RowsAddLive          ; narrower
RszWide:
                ld      a,(RszWasWH+1)
                inc     hl                      ; WinH
                cp      (hl)
                jp      z,RowsLiveText
                jp      nc,RowsAddLive          ; lower
                jp      RowsLiveText
RszClamp:
                jr      c,RszMinimum
                inc     a
                cp      b
                ret     nc
RszMinimum:
                ld      a,b
                ret
; Z when the live window is a Commander.
RszIsCmd:
                ld      hl,(WinApp)
                ld      de,AppCommander
                or      a
                sbc     hl,de
                ret
