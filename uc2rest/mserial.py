import serial
import json
import os
import queue
import threading
import time
import sys
try:
    from serial.tools  import list_ports
    from serial.serialutil import SerialException
    IS_SERIAL = True
except ImportError:
    IS_SERIAL = False
    class SerialException(Exception):
        pass

T_SERIAL_WARMUP = 2.5
class Serial:
    def __init__(self, port, baudrate=115200, timeout=5,
                 identity="UC2_Feather", parent=None, DEBUG=False,
                 skipFirmwareCheck=False, device_id=None, requireMaster=False):

        self.serialdevice = None
        self.serialport = port
        self.baudrate = baudrate
        self.timeout = timeout
        self._parent = parent
        self.manufacturer = ""
        self.skipFirmwareCheck = skipFirmwareCheck
        # Connect only to a specific board / only to the CANopen master.
        # device_id pins a physical board by its USB serial number (or a
        # substring of the port path / hwid). requireMaster makes auto-discovery
        # skip any board whose firmware does NOT report a "*_master" pindef, so a
        # motor/slave board (ESP32-S3, native USB) is never picked accidentally.
        self.device_id = device_id
        self.requireMaster = requireMaster
        # identity of the board we actually connected to (filled by checkFirmware)
        self.firmware_info = {}
        if self._parent is None:
            import logging
            self._logger = logging.getLogger(__name__)
            self._logger.setLevel(logging.DEBUG)
            self._logger.addHandler(logging.StreamHandler())
        else:
            self._logger = self._parent.logger
        self.identifier_counter = 0 
        self.identity = identity
        self.DEBUG = DEBUG
        self.is_connected = False
        self.write_timeout = 1
        self.read_timeout = 0.02
        self.timeReturnReceived = 1#  0.5

        self.cmdWriteCallBackFct = None
        self.cmdReadCallBackFct = None

        # setup command queue
        self.resetLastCommand = False
        self.responses = {}
        self.commands = {}
        self.lock = threading.Lock()
        self.serialReadLock = threading.Lock()
        self.serialWriteLock = threading.Lock()
        
        # setup callback list for parent modules
        self.callBackList = [] # TODO: We should pop items when list is full

        # QID-based done tracking (new mode)
        self.use_qid_done = False  # Default: use legacy nResponses mode
        self.qid_done_events = {}  # {qid: threading.Event}
        self.qid_done_responses = {}  # {qid: response_data}

        # initialize serial connection
        self.thread = None
        if IS_SERIAL:
            self.serialdevice= self.openDevice(port, baudrate)
        else: 
            ''' this is most likely happening because we work under pyoidide '''
            self._logger.debug("You have to provide the serial interface on your own")

    def breakCurrentCommunication(self):
        self.resetLastCommand = True

    def _freeSerialBuffer(self, ser, timeout=5, timeMinimum=0):
        t0 = time.time()
        # free up any old data
        while True:
            try:
                readLineRaw = self._read(ser)   
                readLine = readLineRaw.decode('utf-8').strip()
                if self.DEBUG and readLine != "": 
                    self._logger.debug(readLine)
                if readLine == "" and time.time()-t0 > timeMinimum:
                    break
            except Exception as e:
                if self.DEBUG: self._logger.error("[FreeSerial]: "+str(e))

                pass
            if time.time()-t0 > timeout:
                return


    def get_port_info(self, port_name):
        """
        Überprüft, ob ein Portname in der Liste der verfügbaren Ports enthalten ist,
        und gibt die zugehörigen Portinformationen zurück.

        :param port_name: Der Name des Ports (z. B. '/dev/ttyUSB0')
        :return: Portinformationen oder None, wenn der Port nicht gefunden wurde
        """
        available_ports = list_ports.comports()
        # /dev/serial/by-id/... (one fixed board) links to the tty that list_ports knows
        real_name = os.path.realpath(port_name) if port_name.startswith("/dev/") else port_name
        for port in available_ports:
            if port.device in (port_name, real_name):
                return port  # Gibt die Portinformationen zurück
        return None  # Port nicht gefunden


    def openDevice(self, port=None, baud_rate=115200, reset=True):
        '''Open the link to the board. reset=False skips the DTR/RTS pulse
        that hard-resets boards with a USB-UART bridge (see tryToConnect);
        use it to re-attach to a board that is known to be running and idle.'''
        try: # try to close an eventually open serial connection
            if str(type(self.ser)) != "<class 'uc2rest.mserial.MockSerial'>":
                self.serialdevice.close()
        except: pass

        # Honour the baudrate passed in — previously tryToConnect used
        # self.baudrate, so any override from openDevice/reconnect was lost.
        if baud_rate:
            self.baudrate = baud_rate

        try:
            # check if port is string and if so within available ports
            if type(port)==str:
                port = self.get_port_info(port)
                if port is None:
                    raise ValueError("Port not found")
                # ttyACM0/ttyACM1 swap when boards are re-plugged: device_id decides
                if not self._portMatchesDeviceId(port):
                    raise ValueError(f"{port.device} is not the board with device_id {self.device_id}")

            for i in range(2): # not good, but sometimes it  needs a second attempt
                isUC2 = self.tryToConnect(port, baudrate=self.baudrate, reset=reset)
                if isUC2:
                    break
            if not isUC2:
                raise ValueError('Wrong Firmware.')
            else:
                self._logger.debug(f"Connected to {port.device} at {self.baudrate} baud.")
            ser = self.serialdevice
            self.is_connected = True
            self.manufacturer = "UC2"

        except Exception as e:
            self._logger.error("[OpenDevice]: "+str(e))
            ser = self.findCorrectSerialDevice()
            if ser is None:
                ser = MockSerial(port, self.baudrate, timeout=.1)
                self.is_connected = False
        ser.write_timeout = self.write_timeout
        if not ser.isOpen():
            ser.open()
        # TODO: Need to be able to auto-connect
        # need to let device warm up and flush out any old data
        self._freeSerialBuffer(ser)

        # remove any remaining thread in case there was one open
        try:
            del self.thread
        except:
            pass
        self.running = True
        self.identifier_counter = 0 # Counter for generating unique identifiers
        self.thread = threading.Thread(target=self._process_commands, daemon=True)
        self.thread.start()

        return ser

    def _portMatchesDeviceId(self, port):
        '''True if `port` matches the configured device_id, or if no device_id
        is set (then everything matches). The device_id is compared as a
        case-insensitive substring against the USB serial number, the port path
        and the hwid, so the user can pin a board by whichever is stable on
        their OS.'''
        if not self.device_id:
            return True
        did = str(self.device_id).lower()
        candidates = [getattr(port, "serial_number", None),
                      getattr(port, "device", None),
                      getattr(port, "hwid", None)]
        return any(c and did in str(c).lower() for c in candidates)

    def _probeDeviceIdentity(self, ser, timeout=2):
        '''Send /state_get and parse the firmware identity block into
        self.firmware_info: {name, version, fwVersion, fwImage, date, author, pindef, isMaster}.
        Used by requireMaster to reject motor/slave boards. Best-effort: returns
        an empty dict (and leaves firmware_info empty) if nothing parses.'''
        info = {}
        try:
            self._write(ser, {"task": "/state_get"})
            ser.write(b'\n')
            buffer = ""
            reading_json = False
            t0 = time.time()
            while time.time() - t0 < timeout:
                raw = self._read(ser)
                try:
                    line = raw.decode('utf-8').strip()
                except Exception:
                    continue
                if line == "":
                    continue
                if line.find("++") >= 0:
                    reading_json = True
                    continue
                if reading_json and line.find("--") >= 0:
                    break
                if reading_json:
                    buffer += line
            if buffer:
                data = json.loads(buffer)
                state = data.get("state", data) if isinstance(data, dict) else {}
                pindef = state.get("pindef", "")
                info = {
                    "name": state.get("identifier_name", ""),
                    "version": state.get("identifier_id", ""),
                    "fwVersion": state.get("identifier_version", ""),
                    "fwImage": state.get("identifier_image", ""),
                    "date": state.get("identifier_date", ""),
                    "author": state.get("identifier_author", ""),
                    "pindef": pindef,
                    "isMaster": "master" in str(pindef).lower(),
                }
        except Exception as e:
            self._logger.debug(f"_probeDeviceIdentity failed: {e}")
        self.firmware_info = info
        return info

    def findCorrectSerialDevice(self):
        '''
        This function tries to find the correct serial device from the list of available ports
        It also checks if the firmware is correct by sending a command and checking for the correct response
        It may be that - depending on the OS - the response may be corrupted
        If this is the case try to hard-code the COM port into the config JSON file
        '''
        _available_ports = list_ports.comports(include_links=False)
        current_os = sys.platform.lower()

        # OS-specific port prefixes and descriptions
        if current_os.startswith("win"):
            ports_to_check = ["COM"]
            descriptions_to_check = ["CH340", "CP2102", "USB Serial"]
        elif current_os.startswith("darwin"):
            # prefer cu.SLAB* over others on mac
            ports_to_check = ["/dev/cu.SLAB", "/dev/cu.wchusb", "/dev/cu.usbmodem", "/dev/cu.usbserial-"]
            descriptions_to_check = ["CH340", "CP2102", "USB-Serial", "USB Serial"]
        else:  # linux or other
            ports_to_check = ["/dev/ttyUSB", "/dev/ttyACM"]
            descriptions_to_check = ["CH340", "CP2102", "USB2.0-Serial", "USB-Serial"]

        # With the WCH driver installed macOS lists a CH340/CH9102 twice, as
        # cu.wchusbserial* (WCH) and cu.usbserial-* (Apple); use the WCH one only.
        # Without it the board is only cu.usbserial-* and must not be skipped.
        has_wch_port = any(p.device.startswith("/dev/cu.wchusb") for p in _available_ports)
        for port in _available_ports:
            # If a specific board was requested, ignore everything else.
            if not self._portMatchesDeviceId(port):
                continue
            if any(port.device.startswith(p) for p in ports_to_check) or \
            any(port.description.startswith(d) for d in descriptions_to_check):
                if current_os.startswith("darwin") and port.device.startswith("/dev/cu.usbserial-") \
                        and has_wch_port:
                    continue
                if self.tryToConnect(port):
                    self.is_connected = True
                    self.manufacturer = port.manufacturer
                    self._logger.debug(f"Found correct USB device: {port.device} - {port.description}")
                    self.serialport = port
                    return self.serialdevice

        self.is_connected = False
        self.serialport = "NotConnected"
        self.serialdevice = None
        self._logger.debug("No USB device connected! Using DUMMY!")
        self.manufacturer = "UC2Mock"
        return None

    def tryToConnect(self, port, baudrate=None, reset=True):
        if baudrate is not None:
            self.baudrate = baudrate
        try:
            self.serialdevice = serial.Serial(port.device, baudrate=self.baudrate, timeout=self.read_timeout, write_timeout=self.write_timeout)
            # close the device - similar to hard reset
            if reset and not port.description == "USB JTAG/serial debug unit": # ESP32S3 won't work like that -> non configured device afterwards 
                self.serialdevice.setDTR(False)
                self.serialdevice.setRTS(True)
                time.sleep(.1)
                self.serialdevice.setDTR(False)
                self.serialdevice.setRTS(False)
                time.sleep(.5)            
            #time.sleep(T_SERIAL_WARMUP)
            self._freeSerialBuffer(self.serialdevice, timeout=2, timeMinimum=1)
            if self.skipFirmwareCheck or self.checkFirmware(self.serialdevice):
                # When only the master may be used, read the firmware identity and
                # reject boards that are not a CANopen master (e.g. ESP32-S3 motor
                # boards on native USB that also speak the UC2 protocol).
                if self.requireMaster:
                    self._probeDeviceIdentity(self.serialdevice)
                    if not self.firmware_info.get("isMaster", False):
                        self._logger.debug(
                            f"Skipping non-master board on {getattr(port, 'device', '?')} "
                            f"(pindef={self.firmware_info.get('pindef', '?')})"
                        )
                        try:
                            self.serialdevice.close()
                        except Exception:
                            pass
                        self.is_connected = False
                        return False
                self.is_connected = True
                self.NumberRetryReconnect = 0
                return True
            else:
                False

        except Exception as e:
            self._logger.debug(f"Trying out port {port} failed: "+str(e))

        return False
    
    def _write(self, serialdevice, payload):
        if type(payload) == dict:
            payload = json.dumps(payload)
        with self.serialWriteLock: # TODO: Seems like this lock is slowing us down a lot - need to test without
            serialdevice.write(payload.encode('utf-8'))
            time.sleep(0.02)
        if self.cmdWriteCallBackFct is not None:
            self.cmdWriteCallBackFct(payload)

            
    def _read(self, serialdevice):
        try:
            mLine = serialdevice.readline()
            if self.cmdReadCallBackFct is not None and mLine!=b'' and mLine != b'\n' :
                try:self.cmdReadCallBackFct(mLine)  
                except:pass
            return mLine
        except SerialException as e:
            self._logger.error("Failed to read the line in serial: "+str(e))
            return False
    
    def setWriteCallback(self, callback):
        '''
        We can assign a callback function to output any of the 
        commands that are sent to the serial device
        '''
        self.cmdWriteCallBackFct = callback
        
    def setReadCallback(self, callback):    
        '''
        We can assign a callback function to output any of the
        responses that are received from the serial device
        '''
        self.cmdReadCallBackFct = callback
    
    def checkFirmware(self, ser):
        """Check if the firmware is correct
        We do not do that inside the queue processor yet
        """
        path = "/state_get"
        payload = {"task": path}

        # write message to the serial
        self._write(ser, payload)
        ser.write(b'\n')
        
        # iterate a few times in case the debug mode on the ESP32 is turned on and it sends additional lines
        for i in range(500):
            # if we just want to send but not even wait for a response
            mReadline = self._read(ser)
            try:
                if self.DEBUG and mReadline != "" and mReadline != "\n" and mReadline != b'' and mReadline != b'\n': 
                    self._logger.debug("[checkFirmware]: "+str(mReadline))
                if mReadline.decode('utf-8').strip() == "++" or mReadline.decode('utf-8').strip().find("++")>=0:
                    self._freeSerialBuffer(ser)
                    return True
                if mReadline.startswith(b'{"task":"/state_get"') and b'"return":1' in mReadline:
                    # bare echo instead of a ++/json/-- reply: nothing here could read its answers
                    self._logger.error(
                        f"The board on {getattr(ser, 'port', '?')} runs an openUC2 XIAO microscopy board "
                        "firmware from before 2026-12-08, which has no readable replies: update it "
                        "(youseetoo/openuc2-seeed-xiaos3-microscopy-board)")
                    return False
            except Exception as e:
                self._logger.error("Error in checkFirmware: "+str(e))
        return False
    
    def _generate_identifier(self):
        self.identifier_counter = (self.identifier_counter % 254) + 1
        return self.identifier_counter          # 1..254, never 0

    def _process_commands(self):
        buffer = ""
        reading_json = False
        currentIdentifier = 0
        nLineCountTimeout = 50 # maximum number of lines read before timeout
        lineCounter = 0
        nFailedCommands = 0
        nFailedCommandsMax = 10
        while self.running:
            try:
                if self.manufacturer == "UC2Mock": 
                    self.running = False
                    break

                # device not ready yet
                if self.serialdevice is None:
                    self.is_connected = False # TODO: We have to indicate if the device is not connected or if it is just not ready yet - otherwise we will have a lot of "Failed to Send" messages in the beginning
                    continue
                # Note: do NOT flip is_connected to True merely because the
                # serialdevice handle exists. The handle survives unplugs on
                # Linux until the next read, so we only consider ourselves
                # connected once a successful read happens below.

                # if we just want to send but not even wait for a response
                with self.serialReadLock:
                    try:
                        mReadline = self._read(self.serialdevice)
                        if mReadline == False :
                            nFailedCommands += 1
                            if nFailedCommands > nFailedCommandsMax:
                                raise Exception("Failed to read the line in serial: "+str(mReadline))
                        line = mReadline.decode('utf-8').strip()
                        if line != "":
                            # Real bytes from the device — mark the link live
                            # and reset the failure counter.
                            self.is_connected = True
                            nFailedCommands = 0
                        if self.DEBUG and line!="":
                            self._logger.debug("[ProcessLines]:"+str(line))
                    except SerialException as e:
                        # Hardware-level error (port disappeared, IO error).
                        # Flip the flag immediately so callers see the truth.
                        self.is_connected = False
                        self._logger.error("SerialException in read loop: "+str(e))
                        nFailedCommands += 1
                        line = ""
                    except Exception as e:
                        self._logger.error("Failed to read the line in serial: "+str(e))
                        nFailedCommands += 1
                        line = ""
                            
                        # if we have a problem with the serial connection, we need to reconnect
                        if nFailedCommands>5:
                            self._logger.debug("Too many failed commands, disconnecting ...")
                            break # TODO: this does not work, the serial lock is aquired and never released - race condition?
                            for i in range(4):
                                nFailedCommands=0
                                if self.reconnect():
                                    self._logger.debug("Reconnected to the serial device")
                                    break
                                else:
                                    self._logger.debug("Failed to reconnect to the serial device")
                                time.sleep(1)
                    
                if line.find("++")>=0:
                    reading_json = True
                    continue
                elif line.find("error") != -1 and currentIdentifier is not None and currentIdentifier >=0 :
                    # if we have an error, we need to reset the last command
                    self._logger.debug("Error - last command did not match the firmware: "+str(self.commands[currentIdentifier]))
                    self.resetLastCommand = True
                    buffer = ""
                    lineCounter = 0
                    reading_json = False
                    self.responses[currentIdentifier].append({"error": 1}) # TODO: Problem: Once we have the turnaround (i.e. %255), the list is already occupied with information 
                    self.responses[currentIdentifier].append({"qid": currentIdentifier})
                elif line.find("--")>=0 or lineCounter>nLineCountTimeout:
                    lineCounter = 0
                    reading_json = False
                    try:
                        json_response = json.loads(buffer)
                        if self.DEBUG: self._logger.debug("[ProcessCommands]: "+str(json_response))
                        if len(self.callBackList) > 0:
                            for callback in self.callBackList:
                                # check if json has key
                                try:
                                    if callback["pattern"] in json_response:
                                        callback["callbackfct"](json_response)
                                except Exception as e:
                                    self._logger.error("[ProcessCommands Casting Callbacks]: "+str(e))

                    except Exception as e:
                        self._logger.error("Failed to load the json from serial %s" % buffer)
                        self._logger.error("Error: %s" % str(e))
                        json_response = {}
                        #reading_json = True

                    try:
                        currentIdentifier = json_response["qid"]
                    except Exception:
                        # e.g. the trailing {"return": 1} that /laser_act sends after its
                        # {"qid": n, "state": "done"}: it belongs to the command before
                        # it, where it is filed below. Not an error (was logged as one
                        # on every LED/laser switch).
                        if self.DEBUG:
                            self._logger.debug(f"Response without qid, filed under qid {currentIdentifier}: {json_response}")

                    # Check for QID done/state notification from firmware
                    if self.use_qid_done and "state" in json_response:
                        state_val = json_response["state"]
                        resp_qid = json_response.get("qid", -1)
                        if state_val in ("done", "error", "timeout", "paused") and resp_qid in self.qid_done_events:
                            self.qid_done_responses[resp_qid] = json_response.copy()
                            self.qid_done_events[resp_qid].set()

                    with self.lock:
                        try: # TODO: THis looks fishy   an
                            self.responses[currentIdentifier].append(json_response.copy())
                        except Exception as e:
                            #self._logger.error("Failed to append the response: "+str(e))
                            self.responses[currentIdentifier] = list()
                            self.responses[currentIdentifier].append(json_response.copy())
                        buffer = ""      # reset buffer

                # detect a reboot of the device and return the current QIDs
                elif line == "reboot":
                    self._logger.warning("Device rebooted")
                    self.resetLastCommand = True
                    buffer = ""
                    lineCounter = 0
                    reading_json = False
                    self.responses[currentIdentifier].append({"reboot": 1})
                    self.responses[currentIdentifier].append({"qid": currentIdentifier})

                if reading_json:
                    buffer += line
                    lineCounter +=1
            except Exception as e:
                self._logger.error("Error in processing serial commands: "+str(e))
        self.running = False
        self.is_connected = False

    def get_json(self, path, timeout=1):
        message = {"task":path}
        message = json.dumps(message)
        return self.sendMessage(message, nResponses=0, timeout=timeout)

    def post_json(self, path, payload, getReturn=True, nResponses=1, timeout=100, accept=None):
        """Make an HTTP POST request and return the JSON response.
        accept: see sendMessage."""
        if payload is None:
            payload = {}
        if "task" not in payload:
            payload["task"] = path

        # write message to the serial
        if not getReturn:
            nResponses = -1
        writeResult = self.sendMessage(command=payload, nResponses=nResponses, timeout=timeout, accept=accept)
        return writeResult

    def writeSerial(self, payload):
        return self.sendMessage(payload, nResponses=-1)

    def breakCurrentCommunication(self):
        pass # not needed anymore

    def readSerial(self, qid=0, timeout=1):
        t0 = time.time()
        while time.time()-t0<timeout:
            try:
                return self.responses[qid]
            except:
                pass
        return {"timeout": 1}

    def register_callback(self, callback, pattern):
        '''
        we need to add a callback function to a list of callbacks that will be read during the serial communication
        loop
        '''
        self.callBackList.append({"callbackfct":callback, "pattern":pattern})

    def sendMessage(self, command, nResponses=1, timeout = 20, accept=None):
        '''
        Sends a command to the device and optionally waits for a response.
        If nResponses is 0, then the command is sent but no response is expected.
        If nResponses is 1, then the command is sent and the response is returned.
        If nResponses is >1, then the command is sent and a list of responses is returned.
        accept: optional predicate on one response. Responses are routed by their qid, and the
        firmware also tags unsolicited frames with a qid (a motor's position push carries the
        qid of that motor's last move; qids wrap after 254 commands), so the first frame with
        our qid need not be the answer. With accept, wait until a response satisfies it and
        return [that response] + the others.
        '''
        if type(command) == str:
            command = json.loads(command)
        identifier = self._generate_identifier()
        command["qid"] = identifier # TODO: we should switch to UUID or hash or something an
        # in case we have the turnaround of the identifier, we need to clear the old responses,
        # and the "wrong command" mark of the qid's last use: the firmware's generic error reply
        # {"qid": -1} was filed under -1 and stayed, so every 254 commands the one with qid 1
        # returned "Wrong Command" at once - a blocking move did not wait (FRAME, 2026-12-22)
        with self.lock:
            if identifier in self.responses:
                del self.responses[identifier]
            self.responses.pop(-identifier, None)
            self.responses[identifier] = []
        try:
            json_command = json.dumps(command)+"\n"
            #self.serialdevice.flush()
            if self.DEBUG and json_command!="": self._logger.debug("[SendingCommands]:"+str(json_command))
            self._write(self.serialdevice, json_command)
        except Exception as e:
            if self.DEBUG: 
                self._logger.error(e) # TODO:  write failed: Device not configured - why?!
                # attempt to reconnect # TODO: do we want that? 
                # self.reconnect()
            return "Failed to Send"
        self.commands[identifier]=command # FIXME: Need to clear this after the response is received
        if nResponses <= 0 or not self.is_connected or self.manufacturer=="UC2Mock":
            time.sleep(0.1)
            return identifier

        # QID-done mode: wait for {"qid":X,"state":"done"} from firmware
        if self.use_qid_done and nResponses > 0:
            event = threading.Event()
            self.qid_done_events[identifier] = event
            self.qid_done_responses.pop(identifier, None)

            # Wait for done event or timeout
            if event.wait(timeout=timeout):
                # Got done notification
                response = self.qid_done_responses.pop(identifier, {})
                self.qid_done_events.pop(identifier, None)
                # Also collect any queued responses
                with self.lock:
                    extra = self.responses.pop(identifier, [])
                return [response] + extra if extra else [response]
            else:
                # Timeout
                self.qid_done_events.pop(identifier, None)
                self.qid_done_responses.pop(identifier, None)
                if self.DEBUG:
                    self._logger.debug("QID done timeout for qid: %s", identifier)
                return "qid_done timeout: " + str(identifier)

        t0 = time.time()
        maxRetry = 3
        iRetry = 0
        while self.running:
            time.sleep(0.002)
            isTimeout = (time.time()-t0)>timeout
            if self.resetLastCommand or isTimeout or not self.is_connected:
                self.resetLastCommand = False
                if self.DEBUG: 
                    self._logger.debug("Communication interrupted by timeout or reset for command: "+str(self.commands[identifier]))
                return "communication interrupted by timeout or reset: "+str(identifier) + " and code:"+str(self.commands[identifier])
            with self.lock:
                if accept is not None and identifier in self.responses:
                    got = self.responses[identifier]
                    hit = next((r for r in got if accept(r)), None)
                    if hit is not None:
                        del self.responses[identifier]
                        others = [r for r in got if r is not hit]
                        if others and self.DEBUG:
                            self._logger.debug(f"qid {identifier}: skipped {len(others)} frame(s) that are not the answer: {others}")
                        return [hit] + others
                elif identifier in self.responses:
                    if len(self.responses[identifier])>=nResponses:
                        returnMessage = self.responses[identifier]
                        # remove the response from the list
                        del self.responses[identifier]
                        return returnMessage
                if -identifier in self.responses:
                    del self.responses[-identifier]
                    self._logger.debug("You have sent the wrong command!")
                    return "Wrong Command"
            isTimeout = time.time()-t0>self.timeReturnReceived
            if isTimeout  and not (identifier in self.responses and len(self.responses[identifier]) > 0):
                if iRetry > maxRetry:
                    self.resetLastCommand = True
                    return "No response received"
                self._logger.debug("It takes too long to get a response, we will resend the last command: "+str(self.commands[identifier]))
                try:
                    ERROR="We have a queue, so after a while we need to resend the wrong command!"
                    iRetry += 1
                    raise Exception(ERROR)
                    self.serialdevice.write(json.dumps(self.commands[identifier]).encode('utf-8'))
                    t0 = time.time()
                    time.sleep(0.1)
                except Exception as e:
                    self._logger.error("Failed to write the line in serial: "+str(e))
            

    def interruptCurrentSerialCommunication(self):
        self.resetLastCommand = True

    def stop(self):
        self.running = False
        self.thread.join()
        self.serialdevice.close()

    def closeSerial(self):
        self.stop()
        self.running = False

    def close(self):
        self.closeSerial()
        
    def reconnect(self, port=None, baudrate=None):
        """Reconnect the serial link.

        Either parameter may be omitted to keep the currently-configured value.
        Returns True on success, False otherwise.
        """
        self._logger.debug(
            f"Reconnecting to the serial device (port={port or self.serialport}, "
            f"baud={baudrate or self.baudrate})"
        )
        self.running = False
        if baudrate is not None:
            self.baudrate = baudrate
        if port is not None:
            self.serialport = port
        try:
            self.serialdevice.close()
        except:
            pass
        # Give the previous thread a moment to exit before we replace it.
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1.0)
        self.serialdevice = self.openDevice(port=self.serialport, baud_rate=self.baudrate)
        if self.serialdevice:
            try:
                self.serialport = self.serialdevice.port
            except Exception:
                pass
            return True
        return False

    def ping(self, timeout=0.5):
        """Quick health check that asks the device for /state_get.

        Returns True if the device responds within ``timeout`` seconds.
        Does NOT disturb the running command loop — uses sendMessage with
        nResponses=1 and a tight timeout. Intended for the strict variant of
        uc2_board_is_connected on the ImSwitch side.
        """
        if not self.is_connected or self.manufacturer == "UC2Mock":
            return False
        try:
            resp = self.sendMessage({"task": "/state_get"}, nResponses=1, timeout=timeout)
            return isinstance(resp, list) and len(resp) > 0
        except Exception as e:
            self._logger.debug(f"ping failed: {e}")
            return False


if __name__ == "__main__":
    # Usage example
    monitor = Serial('/dev/cu.SLAB_USBtoUART', baudsrate=115200)  # Change to your port

    command_to_send = {
            "task": "/state_get"
    }

    command_to_send = {"task":"/motor_act","motor":{"steppers": [{ "stepperid": 3, "position": -1000, "speed": 15000, "isabs": 0, "isaccel":0}]}}

    t0 = time.time()
    response = monitor.sendMessage(command_to_send, nResponses=2)
    print("Response:", response)
    print("time:", time.time()-t0)

    t0 = time.time()
    response = monitor.sendMessage(command_to_send, nResponses=0)
    print("Response:", response)
    print("time:", time.time()-t0)


    #response = monitor.waitForResponse(command_id)

    if response:
        print("Response:", response)

    monitor.stop()


class SerialManagerWrapper:

    def __init__(self) -> None:
        pass

import random
from threading import Thread
class MockSerial:
    def __init__(self, port, baudrate, timeout=1):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.is_open = False
        self.data_buffer = []
        self.thread = Thread(target=self._simulate_data)
        self.thread.daemon = True
        self.thread.start()
        self.is_open = True
        self.manufacturer = "UC2Mock"
        self.BAUDRATES = -1

    def flush(self):
        pass

    def isOpen(self):
        return self.is_open

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False

    def readline(self, timeout=1):
        if not self.is_open:
            raise Exception("Device not connected")
        if len(self.data_buffer) == 0:
            return b''
        data = self.data_buffer
        self.data_buffer = self.data_buffer
        time.sleep(.05)
        return bytes(data)

    def read(self, num_bytes):
        if not self.is_open:
            raise Exception("Device not connected")
        if len(self.data_buffer) == 0:
            return b''
        data = self.data_buffer[:num_bytes]
        self.data_buffer = self.data_buffer[num_bytes:]
        return bytes(data)

    def write(self, data):
        if not self.is_open:
            raise Exception("Device not connected")
        pass  # Do nothing, as it's a mock

    def _simulate_data(self):
        while self.is_open:
            if random.random() < 0.2:  # Simulate occasional data availability
                self.data_buffer.extend([random.randint(0, 255) for _ in range(10)])
            time.sleep(0.1)

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


if __name__ == "__main__":
    # Usage example
    monitor = Serial('/dev/cu.SLAB_USBtoUART', baudrate=128000, DEBUG=True)# 115200)  # Change to your port

    command_to_send = {
            "task": "/state_get"
    }

    command_to_send = {"task":"/motor_act","qid":0,"motor":{"steppers": [{ "stepperid": 3, "position": -1000, "speed": 15000, "isabs": 0, "isaccel":0}]}}

    t0 = time.time()
    response = monitor.sendMessage(command_to_send, nResponses=2)
    print("Response:", response)
    print("time:", time.time()-t0)

    t0 = time.time()
    response = monitor.sendMessage(command_to_send, nResponses=0)
    print("Response:", response)
    print("time:", time.time()-t0)


    #response = monitor.waitForResponse(command_id)

    if response:
        print("Response:", response)
