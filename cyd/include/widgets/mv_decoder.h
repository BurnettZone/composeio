/*
 * mv_decoder.h -- the JPEG block decoder seam of the camera picture logic.
 *
 * A decoder gives the picture in blocks of rows, so that a display that cannot hold a whole picture draws it band by
 * band.  The seam has no other dependency, so a decoder can live in a component of its own, and the host test can stand
 * one over libjpeg beside it.  Nothing in this change implements or calls it: the widget that draws the pictures does.
 */
#ifndef MV_DECODER_H
#define MV_DECODER_H

#include <cstddef>
#include <cstdint>

/* A JPEG decoder that yields the picture in blocks of rows, RGB565 big-endian.  The pointer next()
 * returns belongs to the decoder and stays valid until the next call. */
class MvJpegDecoder {
public:
    virtual ~MvJpegDecoder() = default;
    virtual bool open(const uint8_t* jpeg, size_t len, int* w, int* h) = 0;
    virtual const uint16_t* next(int* rows, bool* err) = 0;   /* nullptr, err=false: no more rows */
    virtual void close() = 0;
};

#endif /* MV_DECODER_H */
