// SPDX-License-Identifier: GPL-2.0-only
// Native macOS IOKit driver for Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu)
// magnetic Pogo-pin keyboard & 4-finger multitouch clickpad (VID 0x17ef, PID 0x62b2).
// Transport: SM8750 QUPv3 WRAP1 SE2 UART (0xa88000, SPI 355) @ 921600 8N1, half-duplex
// tx-en GPIO 29 (450 us settle), power-en GPIO 81, plug-detect GPIO 31 (active-low),
// wake GPIO 87 (active-low).
#include "KeyboardBoard.h"
#include "HidReports.h"
#include "TrackpadMT.h"
#include "TrackpadFeatures.h"
#include "KeyboardUart.h"
#include "ZhiyuPogoSession.h"
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <IOKit/IOMessage.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOService.h>
#include <IOKit/hid/IOHIDDevice.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <pexpert/pexpert.h>
#include <Sm8750BoardServices.h>
#include <Sm8750PowerContract.h>

extern "C" void sm8750_cpu_input_boost(void);
extern "C" void sm8750_gpu_input_boost(void);
extern "C" void sm8750_display_input(void);

// Class name matches tools/build-support/collection.py's Erhai cover multitouch
// rule (IOParentMatch = {IOProviderClass: ErhaiCoverHID}, VID 0x05ac, PID 613, USB).
class ErhaiCoverHID : public IOHIDDevice {
    OSDeclareDefaultStructors(ErhaiCoverHID)
    bool isTrackpad_ = false;
    bool ready_ = false;
    bool closed_ = false;
    IOLock *lock_ = nullptr;
    erhaimt::Features features_{0, true};
    uint8_t ledMask_ = 0;

    IOReturn handleFeature(IOMemoryDescriptor *report, IOOptionBits options, bool write);

  public:
    bool initAs(bool trackpad);
    bool handleStart(IOService *provider) override;
    void handleStop(IOService *provider) override;
    void free() override;
    IOReturn newReportDescriptor(IOMemoryDescriptor **descriptor) const override;
    OSNumber *newVendorIDNumber() const override {
        return OSNumber::withNumber(uint64_t(isTrackpad_ ? 0x05acu : erhaiboard::vid), 32);
    }
    OSNumber *newProductIDNumber() const override {
        return OSNumber::withNumber(uint64_t(isTrackpad_ ? 0x0265u : erhaiboard::pid), 32);
    }
    OSNumber *newLocationIDNumber() const override {
        return OSNumber::withNumber(uint64_t(erhaiboard::uart + (isTrackpad_ ? 1u : 0u)), 32);
    }
    OSString *newTransportString() const override {
        return OSString::withCString(isTrackpad_ ? "USB" : "Serial");
    }
    OSString *newManufacturerString() const override { return OSString::withCString("Lenovo"); }
    OSString *newProductString() const override {
        return OSString::withCString(isTrackpad_ ? "Lenovo TB378FC Pogo Trackpad" : "Lenovo TB378FC Pogo Keyboard");
    }
    OSNumber *newPrimaryUsagePageNumber() const override { return OSNumber::withNumber(1u, 32); }
    OSNumber *newPrimaryUsageNumber() const override {
        return OSNumber::withNumber(uint64_t(isTrackpad_ ? 2u : 6u), 32);
    }
    IOReturn getReport(IOMemoryDescriptor *report, IOHIDReportType reportType, IOOptionBits options) override;
    IOReturn setReport(IOMemoryDescriptor *report, IOHIDReportType reportType, IOOptionBits options) override;
    void pushReport(const uint8_t *bytes, size_t len);
    uint8_t pendingLedMask() const { return __atomic_load_n(&ledMask_, __ATOMIC_ACQUIRE); }
};

OSDefineMetaClassAndStructors(ErhaiCoverHID, IOHIDDevice)

bool ErhaiCoverHID::initAs(bool trackpad)
{
    if (!IOHIDDevice::init()) return false;
    isTrackpad_ = trackpad;
    lock_ = IOLockAlloc();
    return lock_ != nullptr;
}

bool ErhaiCoverHID::handleStart(IOService *provider)
{
    if (!IOHIDDevice::handleStart(provider)) return false;
    setProperty("Built-In", true);
    if (isTrackpad_) {
        setProperty("SupportsGestureScrolling", true);
        setProperty("TrackpadMomentumScroll", true);
    }
    IOLockLock(lock_);
    closed_ = false;
    IOLockUnlock(lock_);
    ready_ = true;
    return true;
}

void ErhaiCoverHID::handleStop(IOService *provider)
{
    ready_ = false;
    if (lock_) {
        IOLockLock(lock_);
        closed_ = true;
        IOLockUnlock(lock_);
    }
    IOHIDDevice::handleStop(provider);
}

void ErhaiCoverHID::free()
{
    if (lock_) { IOLockFree(lock_); lock_ = nullptr; }
    IOHIDDevice::free();
}

IOReturn ErhaiCoverHID::newReportDescriptor(IOMemoryDescriptor **descriptor) const
{
    const uint8_t *src = isTrackpad_ ? erhaimt::kTrackpadDescriptor : erhaikbd::kKeyboardDescriptor;
    const size_t len = isTrackpad_ ? sizeof(erhaimt::kTrackpadDescriptor) : sizeof(erhaikbd::kKeyboardDescriptor);
    auto *buf = IOBufferMemoryDescriptor::withBytes(src, len, kIODirectionNone);
    if (!buf) return kIOReturnNoMemory;
    *descriptor = buf;
    return kIOReturnSuccess;
}

IOReturn ErhaiCoverHID::handleFeature(IOMemoryDescriptor *report, IOOptionBits options, bool write)
{
    IOReturn result = kIOReturnUnsupported;
    IOLockLock(lock_);
    if (closed_) {
        result = kIOReturnOffline;
    } else if (!report) {
        result = kIOReturnBadArgument;
    } else {
        const auto length = report->getLength();
        if (write) {
            uint8_t bytes[2] = {};
            if (length == 0 || length > sizeof(bytes) || report->readBytes(0, bytes, length) != length) {
                result = kIOReturnBadArgument;
            } else if (features_.set(options, bytes, unsigned(length), erhaimt::surface)) {
                result = kIOReturnSuccess;
            }
        } else {
            erhaimt::FeatureReport reply = {};
            const auto status = features_.get(options, erhaimt::surface, length, reply);
            if (status == erhaimt::GetResult::shortBuffer) {
                result = kIOReturnNoSpace;
            } else if (status == erhaimt::GetResult::success) {
                auto *buffer = OSDynamicCast(IOBufferMemoryDescriptor, report);
                if (!buffer && length != reply.length) {
                    result = kIOReturnBadArgument;
                } else if (report->writeBytes(0, reply.bytes, reply.length) != reply.length) {
                    result = kIOReturnError;
                } else {
                    if (buffer) buffer->setLength(reply.length);
                    result = kIOReturnSuccess;
                }
            }
        }
    }
    IOLockUnlock(lock_);
    return result;
}

IOReturn ErhaiCoverHID::getReport(IOMemoryDescriptor *report, IOHIDReportType reportType, IOOptionBits options)
{
    if (isTrackpad_ && reportType == kIOHIDReportTypeFeature) {
        return handleFeature(report, options, false);
    }
    return IOHIDDevice::getReport(report, reportType, options);
}

IOReturn ErhaiCoverHID::setReport(IOMemoryDescriptor *report, IOHIDReportType reportType, IOOptionBits options)
{
    if (isTrackpad_) {
        return reportType == kIOHIDReportTypeFeature ? handleFeature(report, options, true) : kIOReturnUnsupported;
    }
    if (reportType != kIOHIDReportTypeOutput || !report) return kIOReturnUnsupported;
    uint8_t data[2] = {};
    const auto n = report->readBytes(0, data, sizeof(data));
    uint8_t leds = 0;
    if (n == 2 && data[0] == 0x05u) leds = data[1];
    else if (n == 1 && (options & 0xffu) == 0x05u) leds = data[0];
    else return kIOReturnUnsupported;
    __atomic_store_n(&ledMask_, leds, __ATOMIC_RELEASE);
    erhaiuart::notify();
    return kIOReturnSuccess;
}

void ErhaiCoverHID::pushReport(const uint8_t *bytes, size_t len)
{
    if (!ready_ || !bytes || !len) return;
    auto *buf = IOBufferMemoryDescriptor::withBytes(bytes, len, kIODirectionNone);
    if (!buf) return;
    (void)handleReport(buf, kIOHIDReportTypeInput);
    buf->release();
}

class ZhiyuKeyboard : public IOService {
    OSDeclareDefaultStructors(ZhiyuKeyboard)
    static ZhiyuKeyboard *gActive_;
    ErhaiCoverHID *kbdHid_ = nullptr;
    ErhaiCoverHID *tpHid_ = nullptr;
    IOLock *workerLock_ = nullptr;
    bool workerExited_ = true;
    bool pmJoined_ = false;
    bool wentOff_ = false;
    bool sleepWanted_ = false;
    bool sleepParked_ = false;
    uint32_t sleeps_ = 0;
    zhiyupogo::StreamFramer framer_;
    zhiyupogo::PowerMachine powerState_{};
    erhaimt::FrameClock tpClock_;
    erhaimt::Trackpad pad_{};
    bool running_ = false;
    uint8_t txKeyIdx_ = 0;
    uint8_t appliedLedMask_ = 0xffu;
    unsigned kbdPackets_ = 0;
    unsigned tpPackets_ = 0;
    unsigned cusPackets_ = 0;

    struct PowerOps {
        ZhiyuKeyboard *self;
        void disarmDetect() { erhaiuart::disarmDetect(); }
        void armDetect() { erhaiuart::armDetect(); }
        bool detected() { return erhaiuart::detected(); }
        bool startUart() { return erhaiuart::start(self); }
        bool stopUart() { return erhaiuart::stop(); }
        void setPower(bool on) { erhaiuart::power(on); }
        void releaseInput(bool kbdDown, bool cusDown) { self->releaseInput(kbdDown, cusDown); }
        void initAttachedDevice() { self->initAttachedDevice(); }
        void publishAttached(bool plugged) {
            self->publishAttachProperties(plugged);
            IOLog("ZhiyuKeyboard: magnetic pogo cover %s\n", plugged ? "attached" : "detached");
        }
    };

    static void workerEntry(void *arg, wait_result_t);
    static void drainRxCallback();
    void workerLoop();
    void drainRx();
    void handlePlainPacket(const uint8_t *pkt, size_t len);
    void sendHostCommand(const uint8_t *plain, size_t len);
    bool sendTrackpadDelta(const erhaiwire::Contacts &prev, const erhaiwire::Contacts &next);
    void publishTouchpad(const zhiyupogo::TouchpadReport &tp);
    void publishAttachProperties(bool plugged);
    void releaseInput(bool kbdDown, bool cusDown);
    void initAttachedDevice();
    bool parkForSleep();

  public:
    bool start(IOService *provider) override;
    void stop(IOService *provider) override;
    IOReturn setPowerState(unsigned long state, IOService *device) override;
};

ZhiyuKeyboard *ZhiyuKeyboard::gActive_ = nullptr;
OSDefineMetaClassAndStructors(ZhiyuKeyboard, IOService)

void ZhiyuKeyboard::drainRx()
{
    uint8_t rx[256];
    unsigned n = 0;
    while ((n = erhaiuart::read(rx, sizeof(rx))) > 0) {
        framer_.feed(rx, n, [this](const uint8_t *plain, size_t plen) {
            handlePlainPacket(plain, plen);
        });
    }
}

void ZhiyuKeyboard::drainRxCallback()
{
    if (ZhiyuKeyboard *self = gActive_) self->drainRx();
}

void ZhiyuKeyboard::sendHostCommand(const uint8_t *plain, size_t len)
{
    uint8_t frame[zhiyupogo::kMaxFrameLen];
    const int encoded = zhiyupogo::encodeFrame(plain, len, txKeyIdx_++ & 0x7fu, frame, sizeof(frame));
    if (encoded > 0) {
        (void)erhaiuart::send(frame, unsigned(encoded), drainRxCallback, nullptr);
    }
}

bool ZhiyuKeyboard::sendTrackpadDelta(const erhaiwire::Contacts &prev, const erhaiwire::Contacts &next)
{
    if (!tpHid_) return false;
    erhaimt::InputReport report = {};
    report.encode(prev, next, erhaimt::surface, tpClock_.next(erhaiuart::milliseconds()));
    if (report.length == 0) return true;
    tpHid_->pushReport(report.bytes, report.length);
    return true;
}

void ZhiyuKeyboard::publishTouchpad(const zhiyupogo::TouchpadReport &tp)
{
    if (!tpHid_) return;
    erhaiwire::Contacts now = {};
    now.buttons = tp.leftButton ? 1u : 0u;
    for (unsigned i = 0; i < tp.fingerCount && i < zhiyupogo::kTpMaxSlots; ++i) {
        const auto &c = tp.fingers[i];
        if (!c.down || c.slot >= erhaiwire::Contacts::slotCount) continue;
        auto &dst = now.slots[c.slot];
        dst.x = c.x;
        dst.y = c.y;
        dst.flags = c.validFinger ? 3u : 2u;
    }
    pad_.raw = now;
    pad_.publish(now, [this](const erhaiwire::Contacts &prev, const erhaiwire::Contacts &next) {
        return sendTrackpadDelta(prev, next);
    });
}

void ZhiyuKeyboard::handlePlainPacket(const uint8_t *pkt, size_t len)
{
    if (!pkt || len == 0) return;
    switch (pkt[0]) {
    case zhiyupogo::kCmdKbdReport: {
        zhiyupogo::KbdReport kbd;
        uint8_t macRep[9];
        if (zhiyupogo::parseKbdReport(pkt, len, kbd) && zhiyupogo::buildMacKeyboardReport(kbd, macRep)) {
            ++kbdPackets_;
            powerState_.noteKbdReport(kbd);
            if (kbdHid_) kbdHid_->pushReport(macRep, sizeof(macRep));
            sm8750_cpu_input_boost();
            sm8750_gpu_input_boost();
            sm8750_display_input();
        }
        break;
    }
    case zhiyupogo::kCmdCuskeyReport: {
        zhiyupogo::CuskeyReport cus;
        uint8_t macRep[5];
        if (zhiyupogo::parseCuskeyReport(pkt, len, cus)) {
            ++cusPackets_;
            powerState_.noteCuskeyReport(cus);
            zhiyupogo::buildMacConsumerReport(cus, macRep);
            if (kbdHid_) kbdHid_->pushReport(macRep, sizeof(macRep));
        }
        break;
    }
    case zhiyupogo::kCmdTouchpadReport: {
        zhiyupogo::TouchpadReport tp;
        if (zhiyupogo::parseTouchpadReport(pkt, len, tp)) {
            ++tpPackets_;
            publishTouchpad(tp);
            sm8750_cpu_input_boost();
            sm8750_gpu_input_boost();
            sm8750_display_input();
        }
        break;
    }
    default:
        break;
    }
}

void ZhiyuKeyboard::publishAttachProperties(bool plugged)
{
    OSBoolean *state = plugged ? kOSBooleanTrue : kOSBooleanFalse;
    setProperty("CoverConnected", state);
    setProperty("erhai-keyboard-attached", state);
    setProperty("erhai-keyboard-in-use", state);
    setProperty("zhiyu-pogo-attached", state);
    messageClients(kIOMessageServicePropertyChange, const_cast<char *>("erhai-keyboard-attached"));
    messageClients(kIOMessageServicePropertyChange, const_cast<char *>("erhai-keyboard-in-use"));
}

void ZhiyuKeyboard::releaseInput(bool kbdDown, bool cusDown)
{
    framer_.reset();
    pad_.release([this](const erhaiwire::Contacts &prev, const erhaiwire::Contacts &next) {
        return sendTrackpadDelta(prev, next);
    });
    if (kbdDown && kbdHid_) {
        const uint8_t emptyKbd[9] = {0x05u};
        kbdHid_->pushReport(emptyKbd, sizeof(emptyKbd));
    }
    if (cusDown && kbdHid_) {
        const uint8_t emptyCus[5] = {0x06u};
        kbdHid_->pushReport(emptyCus, sizeof(emptyCus));
    }
}

void ZhiyuKeyboard::initAttachedDevice()
{
    framer_.reset();
    IOSleep(15);
    uint8_t cmd[6];
    const size_t n = zhiyupogo::buildTpAutosleepCmd(false, cmd);
    sendHostCommand(cmd, n);
    appliedLedMask_ = 0xffu;
}

bool ZhiyuKeyboard::parkForSleep()
{
    if (!__atomic_load_n(&sleepWanted_, __ATOMIC_SEQ_CST)) return false;
    PowerOps ops{this};
    const bool stopped = powerState_.suspend(ops);
    if (!stopped) IOLog("ZhiyuKeyboard: UART quiesce unconfirmed before sleep\n");
    IOLockLock(workerLock_);
    if (__atomic_load_n(&sleepWanted_, __ATOMIC_SEQ_CST) && __atomic_load_n(&running_, __ATOMIC_ACQUIRE)) {
        sleepParked_ = true;
        IOLockWakeup(workerLock_, &sleepParked_, true);
        while (__atomic_load_n(&sleepWanted_, __ATOMIC_SEQ_CST) && __atomic_load_n(&running_, __ATOMIC_ACQUIRE)) {
            IOLockSleep(workerLock_, &sleepWanted_, THREAD_UNINT);
        }
        sleepParked_ = false;
    }
    const bool alive = __atomic_load_n(&running_, __ATOMIC_ACQUIRE);
    IOLockUnlock(workerLock_);
    if (alive && !powerState_.resume(ops)) {
        IOLog("ZhiyuKeyboard: UART2 bring-up failed on wake\n");
    }
    return true;
}

IOReturn ZhiyuKeyboard::setPowerState(unsigned long state, IOService *)
{
    if (!workerLock_) return sm8750power::kAckNow;
    if (state == sm8750power::kOff) {
        IOLockLock(workerLock_);
        if (!__atomic_load_n(&running_, __ATOMIC_ACQUIRE) || workerExited_) {
            IOLockUnlock(workerLock_);
            return sm8750power::kAckNow;
        }
        __atomic_store_n(&sleepWanted_, true, __ATOMIC_SEQ_CST);
        erhaiuart::notify();
        uint64_t deadline = 0;
        // ErhaiButtons.cpp:624: 500 ms park bound (> worst-case ~190 ms pass of attach + TX + quiesce + votes).
        clock_interval_to_deadline(500, kMillisecondScale, &deadline);
        while (!sleepParked_ && !workerExited_ && __atomic_load_n(&running_, __ATOMIC_ACQUIRE) &&
               IOLockSleepDeadline(workerLock_, &sleepParked_, deadline, THREAD_UNINT) != THREAD_TIMED_OUT) {
        }
        const bool parked = sleepParked_;
        const bool firstOff = !wentOff_;
        wentOff_ = true;
        IOLockUnlock(workerLock_);
        if (firstOff) {
            IOLog("ZhiyuKeyboard: sleep %u: %s\n", ++sleeps_,
                  parked ? "parked (UART, power, and IRQs off)" : "park timeout");
        }
        return sm8750power::kAckNow;
    }
    IOLockLock(workerLock_);
    if (!wentOff_) {
        IOLockUnlock(workerLock_);
        return sm8750power::kAckNow;
    }
    wentOff_ = false;
    __atomic_store_n(&sleepWanted_, false, __ATOMIC_SEQ_CST);
    IOLockWakeup(workerLock_, &sleepWanted_, false);
    IOLockUnlock(workerLock_);
    return sm8750power::kAckNow;
}

void ZhiyuKeyboard::workerEntry(void *arg, wait_result_t)
{
    thread_set_thread_name(current_thread(), "ZhiyuKeyboard");
    auto *self = static_cast<ZhiyuKeyboard *>(arg);
    self->workerLoop();
    IOLockLock(self->workerLock_);
    self->workerExited_ = true;
    IOLockWakeup(self->workerLock_, &self->workerExited_, true);
    IOLockWakeup(self->workerLock_, &self->sleepParked_, true);
    IOLockUnlock(self->workerLock_);
}

void ZhiyuKeyboard::workerLoop()
{
    while (__atomic_load_n(&running_, __ATOMIC_ACQUIRE)) {
        const unsigned gen = erhaiuart::generation();
        if (parkForSleep()) continue;
        if (erhaiuart::consumeDetectIrq()) erhaiuart::armDetect();
        PowerOps ops{this};
        powerState_.syncAttach(ops, erhaiuart::detected());

        if (powerState_.uartUp && powerState_.attached && powerState_.powered) {
            drainRx();
            if (kbdHid_) {
                const uint8_t wantLed = kbdHid_->pendingLedMask();
                if (wantLed != appliedLedMask_) {
                    appliedLedMask_ = wantLed;
                    uint8_t cmd[6];
                    const bool capsOn = (wantLed & 0x02u) != 0u;
                    const size_t clen = zhiyupogo::buildHostLedCmd(zhiyupogo::kSubcmdCapsLed, capsOn, cmd);
                    sendHostCommand(cmd, clen);
                }
            }
        }
        if (__atomic_load_n(&sleepWanted_, __ATOMIC_SEQ_CST)) continue;
        erhaiuart::wait(gen, powerState_.attached ? 20u : 250u);
    }
}

bool ZhiyuKeyboard::start(IOService *provider)
{
    unsigned en = 1;
    if (PE_parse_boot_argn("zhiyu-keyboard", &en, sizeof(en)) && en == 0) return false;
    if (!IOService::start(provider)) return false;

    workerLock_ = IOLockAlloc();
    if (!workerLock_) return false;

    if (!erhaiuart::setupPins(this)) {
        IOLockFree(workerLock_);
        workerLock_ = nullptr;
        IOLog("ZhiyuKeyboard: UART2 (0xa88000) pin setup failed\n");
        return false;
    }
    if (!erhaiuart::start(this)) {
        erhaiuart::teardownPins();
        IOLockFree(workerLock_);
        workerLock_ = nullptr;
        IOLog("ZhiyuKeyboard: UART2 (0xa88000) bring-up failed\n");
        return false;
    }
    powerState_.uartUp = true;

    auto cleanupStart = [&]() {
        if (tpHid_) { tpHid_->terminate(); tpHid_->detach(this); OSSafeReleaseNULL(tpHid_); }
        if (kbdHid_) { kbdHid_->terminate(); kbdHid_->detach(this); OSSafeReleaseNULL(kbdHid_); }
        erhaiuart::stop();
        powerState_.uartUp = false;
        erhaiuart::teardownPins();
        IOLockFree(workerLock_);
        workerLock_ = nullptr;
    };

    kbdHid_ = OSTypeAlloc(ErhaiCoverHID);
    tpHid_ = OSTypeAlloc(ErhaiCoverHID);
    if (!kbdHid_ || !tpHid_ || !kbdHid_->initAs(false) || !tpHid_->initAs(true) ||
        !kbdHid_->attach(this) || !kbdHid_->start(this) ||
        !tpHid_->attach(this) || !tpHid_->start(this)) {
        cleanupStart();
        return false;
    }

    publishAttachProperties(false);
    gActive_ = this;
    erhaiuart::armDetect();
    workerExited_ = false;
    __atomic_store_n(&running_, true, __ATOMIC_RELEASE);
    thread_t th = nullptr;
    if (kernel_thread_start(workerEntry, this, &th) != KERN_SUCCESS) {
        __atomic_store_n(&running_, false, __ATOMIC_RELEASE);
        workerExited_ = true;
        gActive_ = nullptr;
        erhaiuart::disarmDetect();
        cleanupStart();
        return false;
    }
    thread_deallocate(th);

    const IOReturn pmRc = sm8750power::join(this);
    pmJoined_ = (pmRc == kIOReturnSuccess);
    if (!pmJoined_) {
        PMstop();
        IOLog("ZhiyuKeyboard: power tree join failed (%#x): keyboard stays active across sleep\n", unsigned(pmRc));
    }

    setName(SM8750_KEYBOARD_SERVICE);
    registerService();
    IOLog("ZhiyuKeyboard: Lenovo TB378FC magnetic pogo keyboard & clickpad ready (UART2 0xa88000 @ %u, pm %#x)\n",
          erhaiboard::baud, unsigned(pmRc));
    return true;
}

void ZhiyuKeyboard::stop(IOService *provider)
{
    if (pmJoined_) {
        pmJoined_ = false;
        PMstop();
    }
    if (workerLock_) {
        IOLockLock(workerLock_);
        __atomic_store_n(&running_, false, __ATOMIC_RELEASE);
        __atomic_store_n(&sleepWanted_, false, __ATOMIC_SEQ_CST);
        IOLockWakeup(workerLock_, &sleepWanted_, true);
        IOLockUnlock(workerLock_);
        erhaiuart::notify();
        IOLockLock(workerLock_);
        while (!workerExited_) IOLockSleep(workerLock_, &workerExited_, THREAD_UNINT);
        IOLockUnlock(workerLock_);
    } else {
        __atomic_store_n(&running_, false, __ATOMIC_RELEASE);
        erhaiuart::notify();
    }
    gActive_ = nullptr;
    erhaiuart::disarmDetect();
    erhaiuart::stop();
    erhaiuart::power(false);
    erhaiuart::teardownPins();
    if (tpHid_) { tpHid_->terminate(); tpHid_->detach(this); OSSafeReleaseNULL(tpHid_); }
    if (kbdHid_) { kbdHid_->terminate(); kbdHid_->detach(this); OSSafeReleaseNULL(kbdHid_); }
    if (workerLock_) { IOLockFree(workerLock_); workerLock_ = nullptr; }
    IOService::stop(provider);
}
