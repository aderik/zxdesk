; Resize in cells. Commit on release, keeping allocations out of
; pointer-motion frames. Minimum frame is 6 x 4 cells. A window whose
; application says APPF_FIXED keeps its size: Resizing stays 0, so the
; release commits nothing.
RszStart:
                ld      hl,(WinApp)
                ld      de,APP_FLAGS
                add     hl,de
                bit     1,(hl)                  ; APPF_FIXED
                ret     nz
                ld      a,1
                ld      (Resizing),a
                ret
RszEnd:
                ld      a,(Resizing)
                or      a
                ret     z
                xor     a
                ld      (Resizing),a
                call    RowsAddLive
                ld      hl,(WinW)
                push    hl
                ld      a,(PtrX)
                srl     a
                srl     a
                srl     a
                ld      hl,WinX
                sub     (hl)
                ld      b,6
                call    RszClamp
                ld      (WinW),a
                ld      a,(PtrY)
                srl     a
                srl     a
                srl     a
                ld      hl,WinY
                sub     (hl)
                ld      b,4
                call    RszClamp
                ld      b,a
                ld      a,WINBOTTOM
                sub     (hl)
                cp      b
                jr      c,RszHeight
                ld      a,b
RszHeight:
                cp      4
                jr      nc,RszAlloc
                ld      a,4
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
                ld      a,(WndCur)              ; a key in this frame may select
                ld      (RszSlot),a             ; another before the compose
                ld      a,3
                ld      (Resizing),a
                jp      RowsAddLive
RszClamp:
                jr      c,RszMinimum
                inc     a
                cp      b
                ret     nc
RszMinimum:
                ld      a,b
                ret
