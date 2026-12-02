// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// @dev The attestation EAS hands to a schema resolver (eas-contracts Common.sol, same field order).
struct Attestation {
    bytes32 uid;
    bytes32 schema;
    uint64 time;
    uint64 expirationTime;
    uint64 revocationTime;
    bytes32 refUID;
    address recipient;
    address attester;
    bool revocable;
    bytes data;
}

interface IEASRead {
    function getAttestation(bytes32 uid) external view returns (Attestation memory);
}

/// @title ReviewResolver — EAS schema resolver for reviews of paid agent calls
/// @notice A review is written to EAS (predeployed on HashKey Chain) as an attestation under a schema that points
/// here. Two parties have to agree before a review counts. Neither can write under the other's name: the market
/// cannot put a review under a buyer's address or change its score, and a buyer cannot write without the market's
/// voucher. What this contract cannot see is the payment itself (it settles on another chain), so whoever holds a
/// gate key is trusted not to vouch for payments that never happened, for example from a wallet of its own.
///  - the buyer writes it: the attestation's attester must be the payer the review names. The buyer signs the
///    review (an EAS delegated attestation) and anyone may carry it to the chain and pay the gas, but EAS records
///    the signer as the attester, so a score nobody signed cannot appear under a buyer's address;
///  - the market vouches for the payment: the review carries a voucher signed by a gate key the owner registered.
///    The gate has checked off-chain that the payment exists, is settled, and was made by that payer. The voucher
///    covers every field of the review, so it cannot be moved to another payment, seller, payer or score.
///    The gate that vouches and the payer must be different keys.
/// The other rules:
///  - only attestations under this resolver's own schema (`schemaUid`), without expiry and not revocable;
///  - one review per payment, for good: a voided review does not free the payment for another one;
///  - the score is 1 to 5, the seller is the attestation's recipient, and a seller cannot be its own payer;
///  - every review names the settlement transaction of its payment (`paymentTx` on `paymentChainId`) and the
///    amount paid, so anyone can look the payment up and check the review against it.
/// It also keeps a per-seller count and score sum. These are the raw record: every review that stands counts
/// the same here, while the market's credit tiers apply further rules off-chain (minimum amount, a cap per payer).
/// @dev A review is never revoked in EAS. A gate can void it here (a refund, a dispute): the attestation stays in
/// EAS as what the buyer said, `reviewOf` turns to `VOIDED`, and it no longer counts. Who voided it is in the event.
/// The owner only manages gates. Keep the owner key apart from the gate key: a gate key that leaks can vouch for
/// payments that never happened and void reviews until the owner removes it; what it voided stays voided.
contract ReviewResolver {
    /// @notice The EAS schema this resolver expects. `paymentRef` is the keccak256 of the market's id for the
    /// paid call; `paymentTx` and `paymentChainId` say where the payment settled; `amountMicros` is the price
    /// paid in millionths of a US dollar; `reasonHash` commits to the review text, which stays off-chain;
    /// `gateR`, `gateS`, `gateV` are the gate's signature over the eight fields before them (`voucherDigest`).
    string public constant SCHEMA =
        "bytes32 paymentRef,bytes32 paymentTx,uint64 paymentChainId,address seller,address payer,uint64 amountMicros,uint8 score,bytes32 reasonHash,bytes32 gateR,bytes32 gateS,uint8 gateV";
    string public constant version = "2.0.0";
    bytes32 public constant VOUCHER_TYPEHASH = keccak256(
        "Voucher(bytes32 paymentRef,bytes32 paymentTx,uint64 paymentChainId,address seller,address payer,uint64 amountMicros,uint8 score,bytes32 reasonHash)"
    );
    bytes32 private constant DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");
    // secp256k1n / 2: a signature with a higher s has a twin with a lower one, and only the lower one is taken
    uint256 private constant HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0;

    address public immutable eas;
    /// @notice UID of the one schema this resolver serves: keccak256(abi.encodePacked(SCHEMA, this, false)).
    bytes32 public immutable schemaUid;
    address public owner;
    address public pendingOwner;

    mapping(address => bool) public isGate;
    /// @notice paymentRef => uid of its review; `VOIDED` once that review was voided; zero if never reviewed.
    mapping(bytes32 => bytes32) public reviewOf;
    bytes32 public constant VOIDED = bytes32(uint256(1));
    mapping(address => uint64) public reviewCount; // seller => reviews that stand
    mapping(address => uint64) public scoreSum; // seller => sum of their scores

    struct Review {
        bytes32 paymentRef;
        bytes32 paymentTx;
        uint64 paymentChainId;
        address seller;
        address payer;
        uint64 amountMicros;
        uint8 score;
        bytes32 reasonHash;
        bytes32 gateR;
        bytes32 gateS;
        uint8 gateV;
    }

    event GateSet(address indexed gate, bool allowed);
    event OwnershipTransferStarted(address indexed owner, address indexed pendingOwner);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event ReviewRecorded(
        bytes32 indexed paymentRef,
        address indexed seller,
        address indexed payer,
        uint8 score,
        uint64 amountMicros,
        bytes32 paymentTx,
        uint64 paymentChainId,
        bytes32 uid
    );
    event ReviewVoided(bytes32 indexed paymentRef, address indexed seller, bytes32 uid, address indexed gate);

    error NotEAS();
    error NotOwner();
    error NotGate();
    error NotPayer();
    error NotPayable();
    error ZeroAddress();
    error BadData();
    error BadScore();
    error SelfReview();
    error RecipientNotSeller();
    error AlreadyReviewed();
    error UnknownReview();
    error WrongSchema();
    error BadTerms();
    error Irrevocable();
    error SelfVouched();

    modifier onlyEAS() {
        if (msg.sender != eas) revert NotEAS();
        _;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    constructor(address eas_, address owner_, address gate) {
        if (eas_ == address(0) || owner_ == address(0)) revert ZeroAddress();
        eas = eas_;
        schemaUid = keccak256(abi.encodePacked(SCHEMA, address(this), false));
        owner = owner_;
        emit OwnershipTransferred(address(0), owner_);
        if (gate != address(0)) {
            isGate[gate] = true;
            emit GateSet(gate, true);
        }
    }

    // ------------------------------------------------------------------ ISchemaResolver
    receive() external payable {
        revert NotPayable();
    }

    function isPayable() external pure returns (bool) {
        return false;
    }

    function attest(Attestation calldata attestation) external payable onlyEAS returns (bool) {
        if (msg.value != 0) revert NotPayable();
        _record(attestation);
        return true;
    }

    function multiAttest(Attestation[] calldata attestations, uint256[] calldata values)
        external
        payable
        onlyEAS
        returns (bool)
    {
        if (msg.value != 0) revert NotPayable();
        if (attestations.length != values.length) revert BadData();
        for (uint256 i = 0; i < attestations.length; ++i) {
            if (values[i] != 0) revert NotPayable();
            _record(attestations[i]);
        }
        return true;
    }

    /// @dev The schema is not revocable, so EAS never gets this far; said here too in case it ever did.
    function revoke(Attestation calldata) external payable onlyEAS returns (bool) {
        revert Irrevocable();
    }

    function multiRevoke(Attestation[] calldata, uint256[] calldata) external payable onlyEAS returns (bool) {
        revert Irrevocable();
    }

    // ------------------------------------------------------------------ views
    /// @notice Average score of a seller's standing reviews, times 100 (0 when there are none).
    function averageTimes100(address seller) external view returns (uint256) {
        uint256 n = reviewCount[seller];
        return n == 0 ? 0 : (uint256(scoreSum[seller]) * 100) / n;
    }

    /// @notice EIP-712 domain of the gate's voucher: this contract on this chain, so a voucher works nowhere else.
    function domainSeparator() public view returns (bytes32) {
        return keccak256(abi.encode(DOMAIN_TYPEHASH, keccak256("ReviewResolver"), keccak256("2"), block.chainid, address(this)));
    }

    /// @notice What a gate signs to vouch for one review: every field, so none can be changed afterwards.
    function voucherDigest(
        bytes32 paymentRef,
        bytes32 paymentTx,
        uint64 paymentChainId,
        address seller,
        address payer,
        uint64 amountMicros,
        uint8 score,
        bytes32 reasonHash
    ) public view returns (bytes32) {
        bytes32 body = keccak256(
            abi.encode(VOUCHER_TYPEHASH, paymentRef, paymentTx, paymentChainId, seller, payer, amountMicros, score, reasonHash)
        );
        return keccak256(abi.encodePacked("\x19\x01", domainSeparator(), body));
    }

    // ------------------------------------------------------------------ gate
    /// @notice Take a review out of the count (a refund, a dispute). The payment stays closed to further reviews.
    /// A payment that has no review yet can be closed the same way: when the market withdraws a review it already
    /// vouched for, the voucher that is out can no longer be used. Nothing was counted, so nothing is subtracted.
    function voidReview(bytes32 paymentRef) external {
        if (!isGate[msg.sender]) revert NotGate();
        bytes32 uid = reviewOf[paymentRef];
        if (paymentRef == bytes32(0) || uid == VOIDED) revert UnknownReview();
        reviewOf[paymentRef] = VOIDED; // the payment cannot be reviewed again, nor voided twice
        address seller;
        if (uid != bytes32(0)) {
            Review memory r = abi.decode(IEASRead(eas).getAttestation(uid).data, (Review));
            seller = r.seller;
            reviewCount[seller] -= 1;
            scoreSum[seller] -= r.score;
        }
        emit ReviewVoided(paymentRef, seller, uid, msg.sender);
    }

    // ------------------------------------------------------------------ owner
    function setGate(address gate, bool allowed) external onlyOwner {
        if (gate == address(0)) revert ZeroAddress();
        isGate[gate] = allowed;
        emit GateSet(gate, allowed);
    }

    function transferOwnership(address newOwner) external onlyOwner {
        pendingOwner = newOwner;
        emit OwnershipTransferStarted(owner, newOwner);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner) revert NotOwner();
        emit OwnershipTransferred(owner, msg.sender);
        owner = msg.sender;
        pendingOwner = address(0);
    }

    // ------------------------------------------------------------------ rules
    function _vouchedBy(Review memory r) private view returns (address) {
        if (uint256(r.gateS) > HALF_N || (r.gateV != 27 && r.gateV != 28)) return address(0);
        bytes32 digest = voucherDigest(
            r.paymentRef, r.paymentTx, r.paymentChainId, r.seller, r.payer, r.amountMicros, r.score, r.reasonHash
        );
        return ecrecover(digest, r.gateV, r.gateR, r.gateS);
    }

    function _record(Attestation calldata a) private {
        // anyone can register another schema that points here; only ours counts
        if (a.schema != schemaUid) revert WrongSchema();
        // a review never expires and is never revoked in EAS: what counts is decided here alone
        if (a.expirationTime != 0 || a.revocable) revert BadTerms();
        if (a.data.length != 352) revert BadData(); // eleven static fields, nothing more
        Review memory r = abi.decode(a.data, (Review));
        if (r.paymentRef == bytes32(0) || r.seller == address(0) || r.payer == address(0)) revert BadData();
        // a review without a payment to point at, or of a payment of nothing, is not a review of a paid call
        if (r.paymentTx == bytes32(0) || r.paymentChainId == 0 || r.amountMicros == 0) revert BadData();
        if (r.score < 1 || r.score > 5) revert BadScore();
        if (r.seller == r.payer) revert SelfReview();
        if (a.recipient != r.seller) revert RecipientNotSeller();
        // the buyer wrote it: EAS has checked the signature of whoever it names as attester
        if (a.attester != r.payer) revert NotPayer();
        // the market vouched for the payment behind it
        address gate = _vouchedBy(r);
        if (gate == address(0) || !isGate[gate]) revert NotGate();
        // two parties means two keys: a gate does not vouch for a review it wrote itself
        if (gate == r.payer) revert SelfVouched();
        if (reviewOf[r.paymentRef] != bytes32(0)) revert AlreadyReviewed();
        reviewOf[r.paymentRef] = a.uid;
        reviewCount[r.seller] += 1;
        scoreSum[r.seller] += r.score;
        emit ReviewRecorded(r.paymentRef, r.seller, r.payer, r.score, r.amountMicros, r.paymentTx, r.paymentChainId, a.uid);
    }
}
