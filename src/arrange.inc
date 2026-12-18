; Window arrangements, ported from arrange.inc onto the cell grid.
; Both are spread over frames (lf-1965): in one frame the 63.7 ms of
; a TILE with three windows and the 50.8 ms of a CASCADE dropped three
; at 60 Hz, and the place alone (the selects, the buffers, the
; Commander's pages) was 27 ms of it. The frame of the pick paints the
; desktop over rows 1 to 22 and leaves the windows to ArrStep, which
; WinRedraw runs instead of a repaint while ArrJob is set: one window
; at a time, back to front, a frame for its place, one for its
; compose, one for its blit and one for that blit's flush. Every
; frame shows the desktop and the windows done so far at their new
; places, the ones behind first, so no window stands at its old place
; over a moved one, and the last is the compositor's screen.
; Cascade walks back to front from (1, WINTOP+1), two columns and
; one title row per window, clamped to the desktop. Z order is kept.
WndCascade:
                ld      a,(WndCount)
                or      a
                ret     z
                ld      hl,ArrCells             ; no cells: cascade places
                ld      b,2*WNDMAX
ArcZero:
                ld      (hl),0
                inc     hl
                djnz    ArcZero
                jp      ArrStart
; ArrI's place in the cascade, the live window being that one.
ArcOne:
                ld      a,(ArrI)
                ld      b,a
                ld      a,(WndCount)
                dec     a
                sub     b
                ld      b,a
                add     a,a
                inc     a
                ld      c,a
                ld      a,(WinW)
                neg
                add     a,SCRCOLS
                cp      c
                jr      c,ArcX
                ld      a,c
ArcX:
                ld      (WinX),a
                ld      (WinOldX),a
                ld      a,b
                add     a,WINTOP+1
                ld      c,a
                ld      a,(WinH)
                neg
                add     a,WINBOTTOM
                cp      c
                jr      c,ArcY
                ld      a,c
ArcY:
                ld      (WinY),a
                ld      (WinOldY),a
                xor     a
                ld      (WinMoved),a
                jp      ArsTouch

; Tile front to back: whole, halves, left plus two right cells,
; or quarters. Allocate before releasing each old buffer: a refused
; allocation leaves that window's geometry and buffer intact. State
; travels through WndSelect, including each notepad's own document.
; A Commander or picker needs 30x6 for its two panes (lf-1964): with
; one on the desktop the set has full-width cells, a Commander's
; first, front to back, the other windows' after them (ArrRest).
; The cells are given out here, front to back from the records
; (ArrCells), and taken up by ArrStep back to front.
WndTile:
                ld      a,(WndCount)
                or      a
                ret     z
                call    WndFlushRec             ; the live record's app too
                ld      a,(WndCount)
                ld      b,a
                ld      c,0
                ld      hl,WndZ
ArtCount:
                call    ArrIsCmd
                jr      nz,ArtCounted
                inc     c
ArtCounted:
                inc     hl
                djnz    ArtCount
                ld      a,(WndCount)
                dec     a
                ld      e,a
                ld      d,0
                ld      hl,ArrTileAt
                add     hl,de
                ld      a,(hl)
                add     a,c
                ld      e,a
                ld      hl,ArrSets
                add     hl,de
                ld      e,(hl)
                ld      hl,ArrTiles
                add     hl,de
                ld      (ArrTab),hl
                ld      a,c
                add     a,a
                add     a,a
                ld      e,a
                add     hl,de
                ld      (ArrRest),hl
                xor     a
                ld      (ArrI),a
ArtLoop:
                ld      a,(ArrI)
                ld      e,a
                ld      d,0
                ld      hl,WndZ
                add     hl,de
                call    ArrIsCmd
                ld      hl,ArrTab
                jr      z,ArtCursor
                ld      hl,ArrRest
ArtCursor:
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                push    de                      ; its cell
                ex      de,hl
                ld      bc,4
                add     hl,bc
                ex      de,hl
                ld      (hl),d                  ; the cursor on to the next
                dec     hl
                ld      (hl),e
                call    ArrCellAt
                pop     de
                ld      (hl),e
                inc     hl
                ld      (hl),d
                ld      hl,ArrI
                inc     (hl)
                ld      a,(WndCount)
                cp      (hl)
                jr      nz,ArtLoop
; The job from the back window, the desktop painted now. A press or a
; key (EvDispatch) finishes it first; so does a drag, a resize, an
; icon press or a load under way at the start, in this frame.
ArrStart:
                ld      a,(WndCount)
                dec     a
                ld      (ArrI),a
                ld      a,6
                ld      (ArrJob),a
                xor     a
                ld      (WndDirty),a            ; each is touched at its place
                ld      b,WINTOP
                ld      c,WINBOTTOM-WINTOP
                call    RowsAdd
                call    MarkRows
                call    DrawDesktopRows
                xor     a
                ld      (RowsDesk),a            ; done: the service may compose
                ld      a,(Dragging)
                ld      hl,Resizing
                or      (hl)
                ld      hl,DskDrag
                or      (hl)
                ld      hl,NoteMouse
                or      (hl)
                ld      hl,CmdLoadDue
                or      (hl)
                ret     z
; The rest of the job at once, AF and BC kept for EvDispatch.
ArrFinish:
                push    af
                push    bc
ArfLoop:
                ld      a,(ArrJob)
                or      a
                jr      z,ArfDone
                call    ArrStep
                jr      ArfLoop
ArfDone:
                pop     bc
                pop     af
                ret

; A frame of the job, from WinRedraw. ArrJob 6 and 5: the desktop's
; frame and its flush's (22 rows, 10.2 ms at 60 Hz). Then for window
; ArrI: 4 its place, 3 its compose (staying while a wrapped notepad
; is laid out), 2 its blit, 1 the blit's flush, and on to the next.
; Measured with the notepad, the Commander, a calendar and ABOUT
; (fb-tile-four): the longest frame 12.2 ms at 60 Hz, 12.4 at 50.
ArrStep:
                ld      hl,ArrJob
                ld      a,(hl)
                dec     (hl)
                cp      5
                ret     nc
                dec     a
                jp      z,ArsNext
                push    af
                call    ArrSelect
                pop     af
                dec     a
                jr      z,ArsBlit
                dec     a
                jr      z,ArsCompose
                call    ArrCellAt               ; 4: the place
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                ld      a,d
                or      e
                jp      z,ArcOne
                push    de                      ; its cell
                ld      hl,(WinBufP)
                push    hl
                ld      hl,(WinW)               ; old width and height
                push    hl
                ex      de,hl
                inc     hl
                inc     hl
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                ld      (WinW),de
                ld      hl,0
                ld      (WinBufP),hl
                call    WndAllocBuf
                pop     de
                pop     hl
                jr      nc,ArtAllocated
                ld      (WinW),de
                ld      (WinBufP),hl
                pop     hl
                jr      ArsTouch
ArtAllocated:
                call    HeapFree
                pop     hl
                ld      a,(hl)
                ld      (WinX),a
                ld      (WinOldX),a
                inc     hl
                ld      a,(hl)
                ld      (WinY),a
                ld      (WinOldY),a
                xor     a
                ld      (WinMoved),a
                call    RszIsCmd                ; its rows follow the tile's
                call    z,CmdResized            ; height, as a resize's (lf-1949)
ArsTouch:
                ld      a,(WndCur)
                jp      WndTouch
ArsCompose:
                call    NoteLayService          ; a wrapped notepad's layout,
                or      a                       ; which composes it too
                jr      nz,ArsStay
                ld      a,(WndCur)
                call    WndSlotBit
                ld      hl,WndDirty
                ld      c,a
                and     (hl)
                ret     z
                ld      a,c
                cpl
                and     (hl)
                ld      (hl),a
                jp      WinDraw
ArsStay:
                ld      hl,ArrJob
                inc     (hl)
                ret
ArsBlit:
                ld      a,WINBOTTOM
                ld      (RowLo),a
                ld      a,WINTOP
                ld      (RowHi),a
                call    RowsLiveText
                call    MarkRows
                jp      WinBlit
ArsNext:
                ld      hl,ArrI
                ld      a,(hl)
                or      a
                jr      z,ArsDone
                dec     (hl)
                ld      a,4
                ld      (ArrJob),a
                ret
ArsDone:
                call    WrdDone
                call    WndFlushRec             ; the front's record: it was the
                ld      a,(WndZ)                ; live one, its select a no-op
                jp      WndSelect

; HL = an entry of WndZ: Z when its window is a Commander or a picker.
; HL and BC kept.
ArrIsCmd:
                push    bc
                push    hl
                ld      a,(hl)
                call    WndRecAt
                ld      de,WinApp-WinRec
                add     hl,de
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                ld      hl,AppCommander
                or      a
                sbc     hl,de
                pop     hl
                pop     bc
                ret

; HL = ArrI's entry in ArrCells.
ArrCellAt:
                ld      a,(ArrI)
                add     a,a
                ld      e,a
                ld      d,0
                ld      hl,ArrCells
                add     hl,de
                ret

ArrSelect:
                ld      a,(ArrI)
                ld      e,a
                ld      d,0
                ld      hl,WndZ
                add     hl,de
                ld      a,(hl)
                jp      WndSelect

ARRDESKH        equ     WINBOTTOM-WINTOP
ARRHALFH        equ     ARRDESKH/2
ARRTHIRDH       equ     7
; ArrSets from the window count: one set for each number of Commanders
; (0 up to the count), as offsets in ArrTiles. The README's table.
ArrTileAt:      defb    0,2,5,9
ArrSets:        defb    0,0
                defb    4,40,40
                defb    12,48,60,60
                defb    24,72,88,104,120
ArrTiles:
                defb    0,WINTOP,32,ARRDESKH                    ; 0: one
                defb    0,WINTOP,16,ARRDESKH                    ; 4: two
                defb    16,WINTOP,16,ARRDESKH
                defb    0,WINTOP,16,ARRDESKH                    ; 12: three
                defb    16,WINTOP,16,ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    0,WINTOP,16,ARRHALFH                    ; 24: four
                defb    0,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    16,WINTOP,16,ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                ; with Commanders: the full-width cells first
                defb    0,WINTOP,32,ARRHALFH                    ; 40: two
                defb    0,WINTOP+ARRHALFH,32,ARRDESKH-ARRHALFH
                defb    0,WINTOP,32,ARRHALFH                    ; 48: three, one
                defb    0,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    0,WINTOP,32,ARRTHIRDH                   ; 60: three, two or three
                defb    0,WINTOP+ARRTHIRDH,32,ARRTHIRDH
                defb    0,WINTOP+2*ARRTHIRDH,32,ARRDESKH-2*ARRTHIRDH
                defb    0,WINTOP,32,ARRHALFH                    ; 72: four, one
                defb    0,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,5
                defb    16,WINTOP+ARRHALFH+5,16,ARRDESKH-ARRHALFH-5
                defb    0,WINTOP,32,ARRTHIRDH                   ; 88: four, two
                defb    0,WINTOP+ARRTHIRDH,32,ARRTHIRDH
                defb    0,WINTOP+2*ARRTHIRDH,16,ARRDESKH-2*ARRTHIRDH
                defb    16,WINTOP+2*ARRTHIRDH,16,ARRDESKH-2*ARRTHIRDH
                defb    0,WINTOP,32,6                           ; 104: four, three
                defb    0,WINTOP+6,32,6
                defb    0,WINTOP+12,32,6
                defb    0,WINTOP+18,32,ARRDESKH-18
                ; four Commanders do not fit 6 high: they overlap by a
                ; row, the front one lowest, so each covers only the
                ; bottom edge of the one behind it.
                defb    0,WINTOP+15,32,ARRDESKH-15              ; 120: four, four
                defb    0,WINTOP+10,32,6
                defb    0,WINTOP+5,32,6
                defb    0,WINTOP,32,6
