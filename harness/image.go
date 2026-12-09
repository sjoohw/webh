package main

import (
	"bytes"
	"encoding/base64"
	"errors"
	"fmt"
	"image"
	"image/color"
	"image/draw"
	_ "image/gif"
	"image/jpeg"
	_ "image/png"
	"os"
	"path/filepath"
	"strings"
)

const (
	viewImageMaxSourceBytes = 40 << 20 // refuse absurdly large source files
	viewImageDefaultMaxDim  = 1024
	viewImageDefaultMaxKB   = 200
	viewImageMinDim         = 160
)

var viewImageQualities = []int{85, 75, 65, 55, 45}

// toolViewImage reads a PNG/JPEG/GIF under the workspace and re-encodes it as a
// size-capped JPEG (base64) so the LLM can look at it. Alpha is flattened onto white.
func toolViewImage(workspaceRoot, relPath string, maxDim, maxKB int) (map[string]any, error) {
	safePath, err := resolveSafePath(workspaceRoot, relPath)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(safePath)
	if err != nil {
		return nil, err
	}
	if info.IsDir() {
		return nil, errors.New("디렉토리는 이미지로 열 수 없습니다")
	}
	if info.Size() > viewImageMaxSourceBytes {
		return nil, fmt.Errorf("이미지 파일이 너무 큽니다 (%d MB 초과)", viewImageMaxSourceBytes>>20)
	}
	if maxDim <= 0 {
		maxDim = viewImageDefaultMaxDim
	}
	if maxDim < viewImageMinDim {
		maxDim = viewImageMinDim
	}
	if maxKB <= 0 {
		maxKB = viewImageDefaultMaxKB
	}
	maxBytes := maxKB * 1024

	f, err := os.Open(safePath)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	src, format, err := image.Decode(f)
	if err != nil {
		ext := strings.ToLower(filepath.Ext(safePath))
		return nil, fmt.Errorf("지원하지 않는 이미지 형식입니다 (%s). PNG, JPEG, GIF만 열 수 있습니다", ext)
	}
	ob := src.Bounds()
	origW, origH := ob.Dx(), ob.Dy()
	if origW <= 0 || origH <= 0 {
		return nil, errors.New("이미지 크기가 0입니다")
	}

	// Flatten onto white once (handles transparency in PNG/GIF)
	flat := image.NewRGBA(image.Rect(0, 0, origW, origH))
	draw.Draw(flat, flat.Bounds(), &image.Uniform{C: color.White}, image.Point{}, draw.Src)
	draw.Draw(flat, flat.Bounds(), src, ob.Min, draw.Over)

	w, h := fitWithin(origW, origH, maxDim)
	for {
		scaled := flat
		if w != origW || h != origH {
			scaled = downscaleBox(flat, w, h)
		}
		for _, q := range viewImageQualities {
			var buf bytes.Buffer
			if err := jpeg.Encode(&buf, scaled, &jpeg.Options{Quality: q}); err != nil {
				return nil, err
			}
			if buf.Len() <= maxBytes {
				return map[string]any{
					"path":        relPath,
					"mime":        "image/jpeg",
					"data_b64":    base64.StdEncoding.EncodeToString(buf.Bytes()),
					"width":       w,
					"height":      h,
					"orig_width":  origW,
					"orig_height": origH,
					"orig_format": format,
					"bytes":       buf.Len(),
					"quality":     q,
				}, nil
			}
		}
		if w <= viewImageMinDim && h <= viewImageMinDim {
			return nil, fmt.Errorf("이미지를 %dKB 이하로 줄일 수 없습니다", maxKB)
		}
		w, h = fitWithin(w, h, maxInt(viewImageMinDim, maxInt(w, h)*3/4))
	}
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

// fitWithin scales (w,h) so the longer side is at most maxDim, keeping aspect ratio.
func fitWithin(w, h, maxDim int) (int, int) {
	if w <= maxDim && h <= maxDim {
		return w, h
	}
	if w >= h {
		nh := h * maxDim / w
		if nh < 1 {
			nh = 1
		}
		return maxDim, nh
	}
	nw := w * maxDim / h
	if nw < 1 {
		nw = 1
	}
	return nw, maxDim
}

// downscaleBox averages source pixels per destination pixel (area resampling),
// which keeps thin waveform lines and text legible better than nearest-neighbour.
func downscaleBox(src *image.RGBA, dw, dh int) *image.RGBA {
	sw, sh := src.Bounds().Dx(), src.Bounds().Dy()
	dst := image.NewRGBA(image.Rect(0, 0, dw, dh))
	for y := 0; y < dh; y++ {
		y0 := y * sh / dh
		y1 := (y + 1) * sh / dh
		if y1 <= y0 {
			y1 = y0 + 1
		}
		for x := 0; x < dw; x++ {
			x0 := x * sw / dw
			x1 := (x + 1) * sw / dw
			if x1 <= x0 {
				x1 = x0 + 1
			}
			var r, g, b, n uint64
			for sy := y0; sy < y1; sy++ {
				off := sy*src.Stride + x0*4
				for sx := x0; sx < x1; sx++ {
					r += uint64(src.Pix[off])
					g += uint64(src.Pix[off+1])
					b += uint64(src.Pix[off+2])
					off += 4
					n++
				}
			}
			d := y*dst.Stride + x*4
			dst.Pix[d] = uint8(r / n)
			dst.Pix[d+1] = uint8(g / n)
			dst.Pix[d+2] = uint8(b / n)
			dst.Pix[d+3] = 255
		}
	}
	return dst
}
